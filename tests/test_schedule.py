import pytest

from fprime_link_emulator.config import ConfigError
from fprime_link_emulator.schedule import WindowController, WindowSchedule

SIMPLE = {"windows": [{"start_s": 10, "duration_s": 5}, {"start_s": 30, "duration_s": 10}]}


def test_schedule_open_only_inside_windows():
    schedule = WindowSchedule.from_dict(SIMPLE, epoch=100.0)
    states = {t: schedule.is_open(100.0 + t) for t in (0, 9.9, 10, 14.9, 15, 29, 30, 39.9, 40, 99)}
    assert states == {
        0: False, 9.9: False, 10: True, 14.9: True, 15: False,
        29: False, 30: True, 39.9: True, 40: False, 99: False,
    }  # fmt: skip


def test_next_change_walks_edges_then_ends():
    schedule = WindowSchedule.from_dict(SIMPLE)
    edges, now = [], 0.0
    while (now := schedule.next_change(now)) is not None:
        edges.append(now)
    assert edges == [10, 15, 30, 40]


def test_repeating_schedule():
    schedule = WindowSchedule.from_dict(
        {"repeat_period_s": 20, "windows": [{"start_s": 5, "duration_s": 5}]}
    )
    assert [schedule.is_open(t) for t in (4, 5, 9, 10, 25, 29, 30, 2005)] == [
        False, True, True, False, True, True, False, True,
    ]  # fmt: skip
    assert schedule.next_change(12) == 25
    assert schedule.next_change(2000) == 2005


def test_jitter_is_bounded_and_seeded():
    data = {
        "repeat_period_s": 100,
        "windows": [
            {"start_s": 20, "duration_s": 30, "start_jitter_s": 5, "duration_jitter_s": 10}
        ],
    }
    first = WindowSchedule.from_dict(data, seed=1)
    again = WindowSchedule.from_dict(data, seed=1)
    other = WindowSchedule.from_dict(data, seed=2)
    cycles = [first.intervals(c)[0] for c in range(20)]
    assert cycles == [again.intervals(c)[0] for c in range(20)]
    assert cycles != [other.intervals(c)[0] for c in range(20)]
    for cycle, (start, end) in enumerate(cycles):
        assert 15 <= start - cycle * 100 <= 25
        assert 20 <= end - start <= 40
    assert len({round(end - start, 6) for start, end in cycles}) > 1


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"windows": "x"},
        {"windows": [{"start_s": 1}]},
        {"windows": [{"start_s": -1, "duration_s": 1}]},
        {"windows": [{"start_s": 1, "duration_s": 1, "bogus": 1}]},
        {"windows": [{"start_s": 1, "duration_s": 20}], "repeat_period_s": 10},
        {"windows": [], "repeat_period_s": 0},
        [],
    ],
)
def test_invalid_schedule_rejected(data):
    with pytest.raises(ConfigError):
        WindowSchedule.from_dict(data)


def test_controller_defaults_open():
    controller = WindowController()
    assert controller.is_open(0.0)
    assert controller.source(0.0) == "default"
    assert controller.next_change(0.0) is None


def test_controller_follows_schedule():
    controller = WindowController()
    controller.set_schedule(WindowSchedule.from_dict(SIMPLE))
    assert not controller.is_open(0.0)
    assert controller.is_open(12.0)
    assert controller.next_change(0.0) == 10


def test_override_beats_schedule_until_cleared():
    controller = WindowController()
    controller.set_schedule(WindowSchedule.from_dict(SIMPLE))
    controller.set_override(True, 0.0)
    assert controller.is_open(0.0) and controller.source(0.0) == "override"
    assert controller.next_change(0.0) is None
    controller.set_override(False, 12.0)
    assert not controller.is_open(12.0)
    controller.clear_override()
    assert controller.is_open(12.0) and controller.source(12.0) == "schedule"


def test_timed_override_expires_back_to_schedule():
    controller = WindowController()
    controller.set_override(False, 0.0, duration_s=5.0)
    assert not controller.is_open(4.9)
    assert controller.next_change(1.0) == 5.0
    assert controller.is_open(5.0)
    assert controller.source(5.0) == "default"


def test_transition_reports_each_change_once():
    controller = WindowController()
    controller.set_schedule(WindowSchedule.from_dict(SIMPLE))
    assert [controller.transition(t) for t in (0, 5, 10, 12, 15, 16)] == [
        False, None, True, None, False, None,
    ]  # fmt: skip


def test_status_shape():
    controller = WindowController()
    controller.set_schedule(WindowSchedule.from_dict(SIMPLE))
    status = controller.status(4.0)
    assert status["open"] is False and status["source"] == "schedule"
    assert status["next_change_in_s"] == 6.0
    assert len(status["schedule"]["windows"]) == 2
