"""Conducted runs: record, known issues, trends, report, stress plans, settings, conductor."""

import datetime as dt
import json
import sys
import threading
import time

import pytest
import yaml

from fprime_link_emulator import passplan
from fprime_link_emulator.conduct import (
    conductor,
    known,
    records,
    report,
    settings,
    stressplan,
    trend,
)

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
ISSUE = "https://github.com/owner/repo/issues/15"


def record(name, verdict="pass", minutes=0, kind="short", **more):
    at = NOW + dt.timedelta(minutes=minutes)
    return {
        "pass": name,
        "kind": kind,
        "start": at.isoformat(),
        "end": (at + dt.timedelta(minutes=5)).isoformat(),
        "loop": "open",
        "ran": at.isoformat(),
        "finished": (at + dt.timedelta(minutes=6)).isoformat(),
        "verdict": verdict,
        "exit_code": 0 if verdict == "pass" else 1,
        "observed": None,
        **more,
    }


def write_plan(path, passes):
    document = {"pass_plan": 1, "timezone": "UTC", "passes": passes}
    path.write_text(json.dumps(document))
    return path


def planned(name, start, seconds, kind="short", **more):
    return {
        "name": name,
        "kind": kind,
        "start": start.isoformat(),
        "end": (start + dt.timedelta(seconds=seconds)).isoformat(),
        **more,
    }


# Records


def test_a_last_record_cut_short_is_dropped_and_the_next_starts_a_line(tmp_path):
    records.append_record(tmp_path, {"pass": "a"})
    with (tmp_path / "passes.jsonl").open("a") as stream:
        stream.write('{"pass": "b", "verd')
    assert records.read_records(tmp_path) == [{"pass": "a"}]
    records.append_record(tmp_path, {"pass": "c"})
    # The cut line costs its own record only: the run and its reports go on
    assert records.read_records(tmp_path) == [{"pass": "a"}, {"pass": "c"}]


# Known issues


def test_a_known_issue_names_its_issue_and_one_thing(tmp_path):
    path = tmp_path / "known.yml"
    path.write_text(yaml.safe_dump([{"event": "a.b.C", "issue": ISSUE, "why": "x"}]))
    (entry,) = known.load(path)
    assert entry.covers("event", "a.b.C") and not entry.covers("event", "a.b.CD")
    assert not entry.covers("failure", "a.b.C")
    for wrong in (
        [{"event": "a", "issue": "none", "why": "x"}],
        [{"event": "a", "why": "x"}],
        [{"event": "a", "failure": "b", "issue": ISSUE, "why": "x"}],
        [{"event": "a", "issue": ISSUE, "why": ""}],
        [{"event": "a", "issue": ISSUE, "why": "x"}] * 2,
        {"event": "a"},
    ):
        path.write_text(yaml.safe_dump(wrong))
        with pytest.raises(known.KnownError):
            known.load(path)
    assert known.load(None) == []


def test_a_known_failure_covers_by_substring(tmp_path):
    entry = known.Known("failure", "no data product", ISSUE, "x")
    assert known.find([entry], "failure", "test_files: no data product came down") is entry
    assert known.find([entry], "failure", "missed") is None


def test_a_known_failure_too_short_to_mean_one_thing_is_refused(tmp_path):
    path = tmp_path / "known.yml"
    path.write_text(yaml.safe_dump([{"failure": "e", "issue": ISSUE, "why": "x"}]))
    with pytest.raises(known.KnownError, match="characters"):
        known.load(path)


# Trends


def points(values, hours=1.0):
    return [(NOW + dt.timedelta(hours=hours * index), value) for index, value in enumerate(values)]


def test_a_steady_rise_is_rising_and_reaches_its_limit():
    found = trend.fit(points([100 + 2 * i for i in range(24)]), trend.Rule("m", 5, limit=400))
    assert found.state == "rising" and found.per_day == pytest.approx(48)
    assert dt.datetime.fromisoformat(found.reaches_limit) == NOW + dt.timedelta(hours=150)


def test_few_samples_wait_and_noise_or_a_constant_is_not_a_trend():
    rule = trend.Rule("m", rise_percent=5, limit=400)
    assert trend.fit(points([1, 2, 3]), rule).state == "waiting"
    assert trend.fit(points([100] * 12), rule).state == "flat"
    noise = [100, 140, 90, 130, 95, 150, 85, 120, 100, 135, 90, 125]
    found = trend.fit(points(noise), rule)
    assert found.state == "flat" and found.reaches_limit is None
    small = trend.fit(points([100 + 0.1 * i for i in range(12)]), rule)
    assert small.state == "ok"  # fits, and rises less than asked about


def test_a_series_starts_afresh_when_what_it_resets_on_changes(tmp_path):
    for index in range(30):
        values = {"memory": 100 + (index % 15), "boot": index // 15}
        trend.append(tmp_path, values, NOW + dt.timedelta(hours=index))
    (found,) = trend.trends(tmp_path, [trend.Rule("memory", 5, resets_on="boot")])
    assert found.samples == 15 and found.state == "rising"
    with pytest.raises(ValueError):
        trend.append(tmp_path, {"memory": "much"})
    with pytest.raises(ValueError):
        trend.Rule.from_dict({"name": "m", "typo": 1})


# Report


def test_a_sample_cut_short_is_dropped_and_the_next_starts_a_line(tmp_path):
    trend.append(tmp_path, {"rss": 1.0}, NOW)
    with (tmp_path / trend.SAMPLES).open("a") as stream:
        stream.write('{"time": "2026-12-18T13:0')
    trend.append(tmp_path, {"rss": 3.0}, NOW + dt.timedelta(hours=2))
    assert [values["rss"] for _, values in trend.read(tmp_path)] == [1.0, 3.0]


def conductor_json(run_dir, plan=None, **more):
    born = {"first_start": (NOW - dt.timedelta(hours=1)).isoformat(), **more}
    if plan is not None:
        born["plan"] = str(plan)
    records.store_json(run_dir / "conductor.json", born)


def test_a_failure_fails_its_window_and_is_history_in_the_next(tmp_path):
    conductor_json(tmp_path)
    records.append_record(tmp_path, record("a", "fail"))
    records.append_record(tmp_path, record("b", "pass", minutes=120))
    whole = report.build(tmp_path, now=NOW + dt.timedelta(hours=3))
    assert whole["verdict"] == "fail" and whole["failures"][0].startswith("a: ")
    later = report.build(
        tmp_path, now=NOW + dt.timedelta(hours=3), since=NOW + dt.timedelta(hours=1)
    )
    assert later["verdict"] == "pass" and later["failed"] == 1 and later["window"]["passes"] == 1


def test_window_reports_move_on_and_judge_each_record_once(tmp_path):
    conductor_json(tmp_path)
    records.append_record(tmp_path, record("a", "fail"))
    assert report.write(tmp_path, window=True)["verdict"] == "fail"
    assert report.write(tmp_path, window=True)["verdict"] == "pass"  # nothing new: nothing failed
    assert report.write(tmp_path)["verdict"] == "fail"  # the whole run still shows it
    assert (tmp_path / "window-summary.md").exists() and (tmp_path / "summary.md").exists()
    assert report.main([str(tmp_path), "--window"]) == 0


def test_a_record_written_late_with_an_early_time_is_still_judged(tmp_path):
    """The window is by place in the record: a failure stamped before the report before, and
    written after it, fails the next window"""
    conductor_json(tmp_path)
    assert report.write(tmp_path, window=True)["verdict"] == "pass"
    judged = json.loads((tmp_path / "judged.json").read_text())
    assert judged["records"] == 0
    records.append_record(tmp_path, record("a", "fail", minutes=-600))
    assert report.write(tmp_path, window=True)["verdict"] == "fail"
    assert report.write(tmp_path, window=True)["verdict"] == "pass"


def test_a_window_file_cut_short_or_ahead_of_the_clock_loses_no_failure(tmp_path):
    conductor_json(tmp_path)
    records.append_record(tmp_path, record("a", "fail"))
    (tmp_path / "judged.json").write_text('{"until": "2026-')
    assert report.write(tmp_path, window=True)["verdict"] == "fail"  # judged once, not refused
    assert report.write(tmp_path, window=True)["verdict"] == "pass"
    ahead = dt.datetime.now(UTC) + dt.timedelta(days=3)
    records.store_json(tmp_path / "judged.json", {"until": ahead.isoformat()})
    summary = report.write(tmp_path, window=True)
    assert dt.datetime.fromisoformat(summary["window"]["since"]) < ahead


def test_only_a_failure_a_test_stated_can_be_known(tmp_path):
    """A restart, a missed pass and a test that gave no failure are covered by no entry"""
    conductor_json(tmp_path)
    wide = [known.Known("failure", "e", ISSUE, "x")]
    records.append_record(tmp_path, record("a", "missed"))
    records.append_record(tmp_path, record("b", "fail", minutes=10))
    risen = {"boot_count_before": 4, "boot_count": 5}
    records.append_record(tmp_path, record("c", minutes=20, observed=risen))
    summary = report.build(tmp_path, now=NOW + dt.timedelta(hours=1), known=wide)
    assert len(summary["failures"]) == 3 and not summary["known_failures"]


def test_a_restart_between_two_passes_is_seen_whatever_the_later_one_started_from(tmp_path):
    conductor_json(tmp_path)
    records.append_record(tmp_path, record("a", observed={"boot_count_before": 4, "boot_count": 4}))
    later = {"boot_count_before": 9, "boot_count": 9}
    records.append_record(tmp_path, record("b", minutes=10, observed=later))
    summary = report.build(tmp_path, now=NOW + dt.timedelta(hours=1))
    assert summary["verdict"] == "fail" and "start count 4 to 9" in summary["failures"][0]


def test_a_failure_covered_by_a_known_issue_is_stated_and_does_not_fail(tmp_path):
    conductor_json(tmp_path)
    failures = [{"test": "test_files", "message": "no data product came down"}]
    records.append_record(tmp_path, record("a", "fail", failures=failures))
    entry = known.Known("failure", "no data product", ISSUE, "radio cut")
    summary = report.build(tmp_path, now=NOW + dt.timedelta(hours=1), known=[entry])
    assert summary["verdict"] == "pass" and summary["known_failures"]
    assert summary["known_issues"][entry.key] == {"issue": ISSUE, "seen": 1, "seen_in_window": 1}
    # One failure of the pass that is not known still fails it
    failures.append({"test": "test_hash", "message": "a product is damaged"})
    records.append_record(tmp_path, record("b", "fail", failures=failures))
    assert (
        report.build(tmp_path, now=NOW + dt.timedelta(hours=1), known=[entry])["verdict"] == "fail"
    )
    assert "known issue" in report.markdown(summary, records.read_records(tmp_path))


def test_a_failed_test_without_its_failures_is_covered_by_nothing(tmp_path):
    conductor_json(tmp_path)
    records.append_record(tmp_path, record("a", "fail", failures=None))
    entry = known.Known("failure", "no data product", ISSUE, "x")
    assert (
        report.build(tmp_path, now=NOW + dt.timedelta(hours=1), known=[entry])["verdict"] == "fail"
    )


def test_known_events_are_counted_by_name(tmp_path):
    conductor_json(tmp_path)
    observed = {"events": {"WARNING_HI a.b.C (realtime)": 3, "WARNING_HI a.b.CD (recorded)": 1}}
    records.append_record(tmp_path, record("a", observed=observed))
    entry = known.Known("event", "a.b.C", ISSUE, "x")
    summary = report.build(tmp_path, now=NOW + dt.timedelta(hours=1), known=[entry])
    assert summary["known_issues"][entry.key]["seen"] == 3 and summary["verdict"] == "pass"


def test_a_restart_fails_unless_a_disturbance_that_restarts_ran(tmp_path):
    conductor_json(tmp_path)
    observed = {"boot_count_before": 4, "boot_count": 5}
    records.append_record(tmp_path, record("a", observed=observed))
    summary = report.build(tmp_path, now=NOW + dt.timedelta(hours=1))
    assert summary["verdict"] == "fail" and summary["restarts"] == 1
    for disturbance, verdict in (
        ({"name": "kill", "restarts": True, "ran": NOW.isoformat(), "exit_code": 0}, "pass"),
        ({"name": "kill", "restarts": True, "ran": None}, "fail"),  # it did not run
        ({"name": "loss", "restarts": False, "ran": NOW.isoformat(), "exit_code": 0}, "fail"),
    ):
        (tmp_path / "passes.jsonl").unlink()
        records.append_record(tmp_path, record("a", observed=observed, disturbance=disturbance))
        assert report.build(tmp_path, now=NOW + dt.timedelta(hours=1))["verdict"] == verdict
    # Two starts where one was meant
    (tmp_path / "passes.jsonl").unlink()
    twice = {"boot_count_before": 4, "boot_count": 6}
    meant = {"name": "kill", "restarts": True, "ran": NOW.isoformat(), "exit_code": 0}
    records.append_record(tmp_path, record("a", observed=twice, disturbance=meant))
    assert report.build(tmp_path, now=NOW + dt.timedelta(hours=1))["verdict"] == "fail"


def test_a_restart_meant_in_one_pass_may_show_in_the_next_once(tmp_path):
    """The start count is read as a pass opens, the disturbance acts later in it"""
    conductor_json(tmp_path)
    meant = {"name": "kill", "restarts": True, "ran": NOW.isoformat(), "exit_code": 0}
    same = {"boot_count_before": 4, "boot_count": 4}
    risen = {"boot_count_before": 4, "boot_count": 5}
    records.append_record(tmp_path, record("a", observed=same, disturbance=meant))
    assert report.restarts_pending(records.read_records(tmp_path)) == 1
    records.append_record(tmp_path, record("b", verdict="stopped", minutes=10))
    records.append_record(tmp_path, record("c", minutes=20, observed=risen))
    assert report.restarts_pending(records.read_records(tmp_path)) == 0
    assert report.build(tmp_path, now=NOW + dt.timedelta(hours=1))["verdict"] == "pass"
    # The allowance is spent: the next rise has no cause
    again = {"boot_count_before": 5, "boot_count": 6}
    records.append_record(tmp_path, record("d", minutes=30, observed=again))
    summary = report.build(tmp_path, now=NOW + dt.timedelta(hours=1))
    assert summary["verdict"] == "fail" and summary["restarts"] == 1
    # A reading that shows no rise ends the allowance of the passes before it
    (tmp_path / "passes.jsonl").unlink()
    records.append_record(tmp_path, record("a", observed=same, disturbance=meant))
    records.append_record(tmp_path, record("b", minutes=10, observed=same))
    records.append_record(tmp_path, record("c", minutes=20, observed=risen))
    assert report.build(tmp_path, now=NOW + dt.timedelta(hours=1))["verdict"] == "fail"


def test_a_disturbance_whose_command_failed_fails_the_pass(tmp_path):
    conductor_json(tmp_path)
    disturbance = {"name": "kill", "restarts": True, "ran": NOW.isoformat(), "exit_code": 255}
    records.append_record(tmp_path, record("a", disturbance=disturbance))
    summary = report.build(tmp_path, now=NOW + dt.timedelta(hours=1))
    assert summary["verdict"] == "fail" and summary["disturbances"] == {
        "kill": {"passes": 1, "failed": 0}
    }


def test_a_silent_conductor_fails_every_window_unless_stopped_on_purpose(tmp_path):
    conductor_json(tmp_path)
    records.append_record(tmp_path, record("a"))
    late = NOW + dt.timedelta(hours=20)
    for since in (None, NOW + dt.timedelta(hours=18)):
        summary = report.build(tmp_path, now=late, stale_after_s=16 * 3600, since=since)
        assert summary["verdict"] == "fail" and "silent" in summary["failures"][0]
    conductor_json(tmp_path, stopped=(NOW + dt.timedelta(hours=1)).isoformat())
    assert report.build(tmp_path, now=late, stale_after_s=16 * 3600)["verdict"] == "pass"
    # The watch of a run meant to go on gives a stop its time, and then fails on it
    watch = report.build(
        tmp_path, now=late, stale_after_s=16 * 3600, since=late - dt.timedelta(hours=2)
    )
    assert watch["verdict"] == "fail" and "stopped" in watch["failures"][0]
    soon_after = NOW + dt.timedelta(hours=3)
    watch = report.build(tmp_path, now=soon_after, stale_after_s=16 * 3600, since=NOW)
    assert watch["verdict"] == "pass"


def test_a_run_that_samples_fails_the_window_of_a_judged_pass_without_a_sample(tmp_path):
    conductor_json(tmp_path, sampled=True)
    records.append_record(tmp_path, record("a"))
    just = NOW + dt.timedelta(minutes=8)
    assert report.build(tmp_path, now=just)["verdict"] == "pass"  # the sample may be on its way
    later = NOW + dt.timedelta(hours=1)
    summary = report.build(tmp_path, now=later)
    assert summary["verdict"] == "fail" and "sampler" in summary["failures"][0]
    trend.append(tmp_path, {"rss": 1.0}, NOW + dt.timedelta(minutes=7))
    assert report.build(tmp_path, now=later)["verdict"] == "pass"
    # The next window has no judged pass and owes no sample
    assert (
        report.build(tmp_path, now=later, since=NOW + dt.timedelta(minutes=30))["verdict"] == "pass"
    )


def test_a_pass_without_a_record_fails_the_window_it_ended_in(tmp_path):
    plan = write_plan(
        tmp_path / "plan.json",
        [planned("a", NOW, 300), planned("b", NOW + dt.timedelta(hours=4), 300)],
    )
    conductor_json(tmp_path, plan=plan)
    first = report.build(tmp_path, now=NOW + dt.timedelta(hours=1))
    assert first["failures"] == ["a: ended without a record"]
    second = report.build(
        tmp_path, now=NOW + dt.timedelta(hours=3), since=NOW + dt.timedelta(hours=1)
    )
    assert second["verdict"] == "pass"  # `a` belongs to the window before, `b` has not ended
    third = report.build(
        tmp_path, now=NOW + dt.timedelta(hours=5), since=NOW + dt.timedelta(hours=3)
    )
    assert third["failures"] == ["b: ended without a record"]


def test_a_rising_series_fails_only_under_a_rule_that_fails(tmp_path):
    conductor_json(tmp_path)
    for index in range(24):
        trend.append(tmp_path, {"memory": 100 + 2 * index}, NOW + dt.timedelta(hours=index))
    stated = report.build(tmp_path, now=NOW, rules=[trend.Rule("memory", 5)])
    assert stated["verdict"] == "pass" and stated["trends"][0]["state"] == "rising"
    failing = report.build(tmp_path, now=NOW, rules=[trend.Rule("memory", 5, fail=True)])
    assert failing["verdict"] == "fail" and "memory" in failing["failures"][0]
    assert "| memory |" in report.markdown(failing, [])


def test_passes_that_wait_for_planning_fail_only_when_no_planning_pass_is_to_come(tmp_path):
    plan = write_plan(
        tmp_path / "plan.json",
        [planned("s", NOW, 300), planned("m", NOW + dt.timedelta(hours=4), 300, kind="morning")],
    )
    conductor_json(tmp_path, plan=plan, planning_kinds=["morning"])
    records.append_record(tmp_path, record("s", "waiting"))
    assert report.build(tmp_path, now=NOW + dt.timedelta(minutes=10))["verdict"] == "pass"
    late = report.build(tmp_path, now=NOW + dt.timedelta(hours=4, minutes=10))
    assert "no pass has been judged" in late["failures"]


# Stress plans

RULES = {
    "epoch": "2026-12-30T00:00:00+00:00",
    "timezone": "America/Los_Angeles",
    "seed": 7,
    "long": {"every": 8},
    "drain": {"every_blocks": 6, "length_s": 1200},
    "silent_every_blocks": 6,
    "disturbances": {
        "none": {"weight": 80},
        "radio-cut": {"weight": 10},
        "loss": {"weight": 10},
        "kill": {"every_blocks": 2},
    },
}


def test_a_block_depends_on_seed_index_and_rules_only_and_is_a_valid_plan():
    rules = stressplan.Rules.from_dict(RULES)
    assert stressplan.block(3, rules) == stressplan.block(3, rules)
    other = stressplan.Rules.from_dict({**RULES, "seed": 8})
    assert stressplan.block(3, rules) != stressplan.block(3, other)
    for index in range(12):
        passes = stressplan.block(index, rules)
        parsed = passplan.parse_passes({"pass_plan": 1, "timezone": "UTC", "passes": passes})
        start = rules.epoch + dt.timedelta(seconds=index * rules.block_s)
        assert parsed[0].start == start and parsed[0].kind == "morning"
        assert parsed[0].disturbance is None
        assert parsed[-1].end <= start + dt.timedelta(seconds=rules.block_s - 330)
        cost = 5 + sum(3 if item.kind == "evening" else 2 for item in parsed[1:])
        assert cost <= rules.budget


def test_most_passes_are_left_alone_and_placed_disturbances_come_once_in_their_blocks():
    rules = stressplan.Rules.from_dict(RULES)
    blocks = [stressplan.block(index, rules) for index in range(60)]
    data = [item for passes in blocks for item in passes[1:]]
    quiet = sum("disturbance" not in item for item in data)
    assert 0.7 < quiet / len(data) < 0.9
    for index, passes in enumerate(blocks):
        kills = sum(item.get("disturbance") == "kill" for item in passes)
        silent = index % 6 == 3
        assert kills == (1 if index % 2 == 0 and not silent else 0)
        assert (len(passes) == 1) == silent
        if index % 6 == 0:  # the drain pass is long and left alone
            first = passplan.parse_passes({"pass_plan": 1, "timezone": "UTC", "passes": passes})[1]
            assert (first.end - first.start).total_seconds() == 1200 and first.disturbance is None
    cuts = [item for item in data if item.get("disturbance") == "radio-cut"]
    assert cuts and all("radio_end" in item for item in cuts)
    assert all("radio_end" not in item for item in data if item.get("disturbance") != "radio-cut")


def test_the_plan_file_holds_the_blocks_so_far_and_the_next_planning_pass(tmp_path):
    rules = stressplan.Rules.from_dict(RULES)
    plan = tmp_path / "run" / "plan.json"
    assert stressplan.roll(plan, rules, rules.epoch + dt.timedelta(hours=1))
    names = [item["name"] for item in json.loads(plan.read_text())["passes"]]
    assert names[0] == "sp-0000-plan" and names[-1] == "sp-0001-plan"
    assert sum(name.endswith("-plan") for name in names) == 2
    assert not stressplan.roll(plan, rules, rules.epoch + dt.timedelta(hours=2))
    # Twenty minutes before block 1 its passes are in the plan, with the planning pass of block 2
    assert stressplan.roll(plan, rules, rules.epoch + dt.timedelta(hours=3, minutes=45))
    after = [item["name"] for item in json.loads(plan.read_text())["passes"]]
    assert after[: len(names)] == names and after[-1] == "sp-0002-plan"


def test_rules_that_change_leave_the_passes_that_started_as_they_were(tmp_path):
    rules = stressplan.Rules.from_dict(RULES)
    plan = tmp_path / "plan.json"
    now = rules.epoch + dt.timedelta(hours=9)
    stressplan.roll(plan, rules, now)
    before = json.loads(plan.read_text())["passes"]
    started = [item for item in before if dt.datetime.fromisoformat(item["start"]) <= now]
    stressplan.roll(plan, stressplan.Rules.from_dict({**RULES, "seed": 8}), now)
    after = json.loads(plan.read_text())["passes"]
    assert after[: len(started)] == started and after != before
    passplan.load_plan(plan)  # still a plan: no overlap


@pytest.mark.parametrize(
    "wrong",
    [
        {"epoch": "2026-12-30T00:00:00"},
        {"timezone": "Mars/Olympus"},
        {"typo": 1},
        {"block_s": 600},
        {"budget": 3},
        {"data": {"length_s": [300, 100]}},
        {"disturbances": {"loss": {"weight": 1, "every_blocks": 2}}},
        {"disturbances": {"loss": {}}},
        {"disturbances": {"bad name": {"weight": 1}}},
        {"long": {"every": 0}},
    ],
)
def test_rules_that_cannot_give_a_plan_are_refused(wrong):
    with pytest.raises(stressplan.RulesError):
        stressplan.Rules.from_dict({**RULES, **wrong})


# Conductor

TEST = [sys.executable, "-c"]


def a_run(tmp_path, script="pass", **more):
    """A run whose test is a line of Python: it gets the name of the pass as its argument."""
    return conductor.Run(
        run_dir=tmp_path / "run",
        plan=tmp_path / "plan.json",
        test_command=lambda item: [*TEST, script, item["name"]],
        test_cwd=tmp_path,
        lead_s=lambda item: 0.0,
        endless=False,
        **more,
    )


def soon(seconds):
    return conductor.utc_now() + dt.timedelta(seconds=seconds)


def test_each_pass_is_tested_once_and_a_pass_that_ended_is_missed(tmp_path):
    run = a_run(tmp_path, "import sys; sys.exit(sys.argv[1] == 'b')")
    write_plan(
        run.plan,
        [planned("gone", soon(-600), 60), planned("a", soon(0.2), 1), planned("b", soon(1.5), 1)],
    )
    records.store_json(run.run_dir / "conductor.json", {"first_start": soon(-3600).isoformat()})
    assert conductor.conduct(run) == 0
    written = records.read_records(run.run_dir)
    assert [(item["pass"], item["verdict"]) for item in written] == [
        ("gone", "missed"),
        ("a", "pass"),
        ("b", "fail"),
    ]
    assert conductor.conduct(run) == 0  # a second conductor has nothing left to run
    assert len(records.read_records(run.run_dir)) == 3
    born = json.loads((run.run_dir / "conductor.json").read_text())
    assert born["plan"] == str(run.plan) and "stopped" not in born
    assert json.loads((run.run_dir / "summary.json").read_text())["failed"] == 1


def test_a_test_that_cannot_be_started_fails_its_pass_and_the_run_goes_on(tmp_path):
    run = a_run(tmp_path)
    command = run.test_command
    run.test_command = lambda item: ["/no/such/test"] if item["name"] == "a" else command(item)
    write_plan(run.plan, [planned("a", soon(0.2), 1), planned("b", soon(1.5), 1)])
    assert conductor.conduct(run) == 0
    written = records.read_records(run.run_dir)
    assert [(item["pass"], item["verdict"]) for item in written] == [("a", "fail"), ("b", "pass")]
    assert "could not be run" in written[0]["failures"][0]["message"]


def test_a_pass_from_before_the_conductor_first_started_is_not_missed(tmp_path):
    run = a_run(tmp_path)
    write_plan(run.plan, [planned("gone", soon(-600), 60)])
    assert conductor.conduct(run) == 0
    assert records.read_records(run.run_dir) == []


def test_data_passes_wait_until_a_planning_pass_has_run(tmp_path):
    run = a_run(tmp_path, planning_kinds=frozenset({"morning"}))
    write_plan(
        run.plan,
        [
            planned("s1", soon(0.2), 1),
            planned("m", soon(1.5), 1, kind="morning"),
            planned("s2", soon(3), 1),
        ],
    )
    conductor.conduct(run)
    verdicts = [item["verdict"] for item in records.read_records(run.run_dir)]
    assert verdicts == ["waiting", "pass", "pass"]


def test_the_failures_of_the_junit_report_and_what_the_test_observed_go_into_the_record(tmp_path):
    script = (
        "import sys, pathlib; name = sys.argv[1]\n"
        "pathlib.Path(f'{name}.json').write_text('{\"files\": 3}')\n"
        "pathlib.Path(f'{name}.xml').write_text('<testsuites><testsuite>"
        '<testcase name="test_ok"/><testcase name="test_files">'
        '<failure message="no data product came down">trace</failure></testcase>'
        "</testsuite></testsuites>')\n"
        "sys.exit(1)"
    )
    run = a_run(
        tmp_path,
        script,
        junit=lambda item: tmp_path / f"{item['name']}.xml",
        observed=lambda item: tmp_path / f"{item['name']}.json",
    )
    write_plan(run.plan, [planned("a", soon(0.2), 1)])
    conductor.conduct(run)
    (written,) = records.read_records(run.run_dir)
    assert written["observed"] == {"files": 3}
    assert written["failures"] == [{"test": "test_files", "message": "no data product came down"}]


def test_a_disturbance_runs_in_its_pass_and_is_on_record(tmp_path):
    mark = tmp_path / "mark"
    touch = (sys.executable, "-c", f"import pathlib; pathlib.Path({str(mark)!r}).write_text('x')")
    undo = (sys.executable, "-c", f"import pathlib; pathlib.Path({str(mark)!r}).unlink()")
    run = a_run(
        tmp_path,
        "import time; time.sleep(1.5)",
        disturbances={
            "kill": conductor.Disturbance("kill", touch, undo, at_fraction=0.25, restarts=True)
        },
    )
    write_plan(
        run.plan,
        [
            planned("a", soon(0.2), 2, disturbance="kill"),
            planned("b", soon(3), 1, disturbance="other"),
        ],
    )
    conductor.conduct(run)
    first, second = records.read_records(run.run_dir)
    assert first["disturbance"]["restarts"] and first["disturbance"]["exit_code"] == 0
    assert first["start"] < first["disturbance"]["ran"] < first["end"]
    assert first["disturbance"]["after_exit_code"] == 0 and not mark.exists()
    # A name the run has no command for is the test's to act on: it is on record as not run
    assert second["disturbance"] == {"name": "other", "restarts": False, "ran": None}


def test_a_disturbance_does_not_run_when_the_test_ends_before_its_time(tmp_path):
    mark = tmp_path / "mark"
    touch = (sys.executable, "-c", f"import pathlib; pathlib.Path({str(mark)!r}).write_text('x')")
    run = a_run(tmp_path, disturbances={"kill": conductor.Disturbance("kill", touch, at_s=30)})
    write_plan(run.plan, [planned("a", soon(0.2), 60, disturbance="kill")])
    conductor.conduct(run)
    assert records.read_records(run.run_dir)[0]["disturbance"]["ran"] is None and not mark.exists()


def test_a_sample_is_taken_after_each_judged_pass_and_a_broken_sampler_does_not_stop_the_run(
    tmp_path,
):
    run = a_run(tmp_path, sample=(sys.executable, "-c", "print('{\"memory\": 5}')"))
    write_plan(run.plan, [planned("a", soon(0.2), 1), planned("b", soon(1.5), 1)])
    conductor.conduct(run)
    assert [values for _, values in trend.read(run.run_dir)] == [{"memory": 5}] * 2
    run.sample = (sys.executable, "-c", "print('nothing')")
    write_plan(run.plan, [planned("c", soon(0.2), 1)])
    assert conductor.conduct(run) == 0 and len(trend.read(run.run_dir)) == 2


def test_the_planner_is_asked_before_the_plan_is_read(tmp_path):
    run = a_run(tmp_path)
    run.keep_planned = lambda now: write_plan(run.plan, [planned("a", soon(0.2), 1)])
    conductor.conduct(run)
    assert [item["pass"] for item in records.read_records(run.run_dir)] == ["a"]


def test_the_ground_is_started_and_stopped_with_the_conductor(tmp_path):
    mark = tmp_path / "ground-ran"
    script = (
        "import pathlib, signal, sys, time\n"
        f"mark = pathlib.Path({str(mark)!r}); mark.write_text('up')\n"
        "signal.signal(signal.SIGTERM, lambda *_: (mark.write_text('down'), sys.exit(0)))\n"
        "time.sleep(60)"
    )
    run = a_run(tmp_path, ground=conductor.Ground((sys.executable, "-c", script), tmp_path))
    write_plan(run.plan, [planned("a", soon(1.0), 1)])
    conductor.conduct(run)
    assert mark.read_text() == "down" and (run.run_dir / "ground.log").exists()
    run.ground = conductor.Ground(("no-such-ground-command",), tmp_path)
    with pytest.raises(conductor.ConductError):
        conductor.conduct(run)


def a_ground(tmp_path):
    """A ground that writes when it starts and when it is stopped, and its file"""
    marks = tmp_path / "marks"
    script = (
        "import pathlib, signal, sys, time\n"
        f"def mark(word): pathlib.Path({str(marks)!r}).open('a').write(word + '\\n')\n"
        "signal.signal(signal.SIGTERM, lambda *_: (mark('down'), sys.exit(0)))\n"
        "mark('up')\n"
        "time.sleep(60)"
    )
    return conductor.Ground((sys.executable, "-c", script), tmp_path), marks


def wait_for(marks, text):
    deadline = time.monotonic() + 20
    while not (marks.exists() and marks.read_text() == text):
        assert time.monotonic() < deadline, (
            f"the ground wrote {marks.read_text() if marks.exists() else None!r}"
        )
        time.sleep(0.05)


def test_the_ground_is_started_again_when_asked_and_no_pass_is_near(tmp_path):
    ground, marks = a_ground(tmp_path)
    asked = []
    run = a_run(tmp_path, ground=ground)
    run.restart_gap_s = 1.0

    def restart(now):
        wait_for(marks, "up\n" if not asked else "up\ndown\nup\n")
        asked.append(now)
        return len(asked) == 1

    run.restart_ground = restart
    # Asked before "a" (3 s away: quiet), not before "b" (0.6 s after "a" starts), nor in "b"
    write_plan(run.plan, [planned("a", soon(3.0), 0.3), planned("b", soon(3.6), 0.3)])
    conductor.conduct(run)
    assert len(asked) == 1
    assert marks.read_text() == "up\ndown\nup\ndown\n"  # the first was stopped before the second
    assert [item["verdict"] for item in records.read_records(run.run_dir)] == ["pass", "pass"]


def test_the_ground_is_not_started_again_in_a_pass_whose_test_has_ended(tmp_path):
    ground, marks = a_ground(tmp_path)
    asked = []
    run = a_run(tmp_path, ground=ground, restart_ground=lambda now: asked.append(now) or True)
    run.restart_gap_s = 0.5
    write_plan(
        run.plan, [planned("a", soon(0.3), 3)]
    )  # its test ends at once: the pass is still open
    conductor.conduct(run)
    assert not asked and marks.read_text().count("up") == 1
    assert [item["verdict"] for item in records.read_records(run.run_dir)] == ["pass"]


def test_a_ground_that_does_not_start_again_is_started_at_the_next_turn(tmp_path, monkeypatch):
    ground, marks = a_ground(tmp_path)
    start, calls = conductor.start_ground, []

    def failing_once(*given):
        calls.append(given)
        if len(calls) == 2:
            raise conductor.ConductError("the ground did not answer")
        return start(*given)

    monkeypatch.setattr(conductor, "start_ground", failing_once)
    asked = []

    def restart(now):
        wait_for(marks, "up\n")
        asked.append(now)
        return len(asked) == 1

    run = a_run(tmp_path, ground=ground, restart_ground=restart)
    run.restart_gap_s = 1.0
    write_plan(run.plan, [planned("a", soon(3.0), 0.3), planned("b", soon(3.6), 0.3)])
    assert conductor.conduct(run) == 0
    assert len(calls) == 3 and marks.read_text().count("up") == 2
    assert [item["verdict"] for item in records.read_records(run.run_dir)] == ["pass", "pass"]


def test_a_ground_is_stopped_only_when_its_whole_group_is_gone(tmp_path):
    """A launcher that ends at once and leaves its server to end later, as fprime-yamcs does"""
    script = (
        "import signal, subprocess, sys, time\n"
        "child = 'import signal, time; '\n"
        "child += 'signal.signal(signal.SIGTERM, lambda *_: (time.sleep(2), exit()));'\n"
        "child += 'time.sleep(60)'\n"
        "subprocess.Popen([sys.executable, '-c', child])\n"
        "time.sleep(60)"
    )
    process = conductor.start_ground(
        conductor.Ground((sys.executable, "-c", script), tmp_path), tmp_path
    )
    time.sleep(1)  # the server is up
    began = time.monotonic()
    conductor.stop_ground(process)
    assert time.monotonic() - began > 1.5 and not conductor._group_lives(process.pid)


def test_a_test_that_hangs_is_ended_and_its_pass_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(conductor, "GIVE_UP_MIN", dt.timedelta(seconds=0))
    run = a_run(tmp_path, "import time; time.sleep(60)", test_timeout_s=1)
    write_plan(run.plan, [planned("a", soon(0.2), 1)])
    assert conductor.conduct(run, once=True) == 0
    (record,) = records.read_records(run.run_dir)
    assert record["verdict"] == "fail" and "it was ended" in record["failures"][0]["message"]


def test_a_stop_on_purpose_is_on_record_and_the_test_in_progress_is_stopped(tmp_path):
    run = a_run(tmp_path, "import time; time.sleep(30)")
    write_plan(run.plan, [planned("a", soon(0.2), 60)])

    def stop():
        (run.run_dir / conductor.STOP_REQUEST).write_text("")
        import os
        import signal

        os.kill(os.getpid(), signal.SIGTERM)

    timer = threading.Timer(1.5, stop)
    timer.start()
    conductor.conduct(run)
    timer.join()
    assert records.read_records(run.run_dir)[0]["verdict"] == "stopped"
    assert "stopped" in json.loads((run.run_dir / "conductor.json").read_text())


def test_power_is_on_inside_the_wake_windows_only(tmp_path):
    log = tmp_path / "power.log"
    say = f"import sys, pathlib; pathlib.Path({str(log)!r}).open('a').write(sys.argv[1] + '\\n')"
    run = a_run(tmp_path, "import time; time.sleep(0.5)")
    start = soon(2.5)
    write_plan(run.plan, [planned("a", start, 2)])
    run.power_on, run.power_off = (
        (sys.executable, "-c", say, "on"),
        (sys.executable, "-c", say, "off"),
    )
    run.awake = lambda: [(start - dt.timedelta(seconds=1), start + dt.timedelta(seconds=60))]
    conductor.conduct(run)
    assert log.read_text().split() == ["off", "on"]
    lines = (run.run_dir / conductor.POWER_LOG).read_text().splitlines()
    assert [json.loads(line)["power"] for line in lines] == ["off", "on"]
    run.awake = None
    with pytest.raises(conductor.ConductError, match="together"):
        conductor.conduct(run)


# Settings


def test_a_run_is_read_from_a_settings_file(tmp_path):
    (tmp_path / "stress.yml").write_text(yaml.safe_dump({**RULES, "epoch": soon(0).isoformat()}))
    data = {
        "run_dir": "run",
        "plan": "run/plan.json",
        "tests": {
            "morning": {"command": ["plan", "{name}", "{results}/{name}.xml"], "lead_s": 240},
            "default": {"command": ["listen", "{kind}", "{here}"]},
        },
        "junit": "{results}/{name}.xml",
        "planning_kinds": ["morning"],
        "ground": {
            "command": ["ground", "-c", "{here}/gds.yml"],
            "ready_url": "http://localhost:1/",
        },
        "control": "127.0.0.1:50100",
        "stress": "stress.yml",
        "sample": ["./sample.sh", "{run_dir}"],
        "known_issues": "known.yml",
        "power": {"on": ["power", "on"], "off": ["power", "off"], "lead_s": 60},
        "disturbances": {"kill": {"command": ["kill.sh"], "at_fraction": 0.5, "restarts": True}},
    }
    path = tmp_path / "soak.yml"
    # As a person writes it: YAML reads the bare keys on and off of power as true and false
    text = yaml.safe_dump(data).replace("  'on':", "  on:").replace("  'off':", "  off:")
    assert "  on:" in text
    path.write_text(text)
    run = settings.load(path)
    assert run.power_on == ("power", "on") and run.power_off == ("power", "off")
    morning = {"name": "m", "kind": "morning"}
    assert run.test_command(morning) == ["plan", "m", f"{tmp_path}/run/results/m.xml"]
    assert run.lead_s(morning) == 240 and run.lead_s({"name": "s", "kind": "short"}) == 30
    assert run.test_command({"name": "s", "kind": "short"}) == ["listen", "short", str(tmp_path)]
    assert run.junit(morning) == tmp_path / "run" / "results" / "m.xml"
    assert (
        run.ground.command == ("ground", "-c", f"{tmp_path}/gds.yml") and run.ground.cwd == tmp_path
    )
    assert run.sample == ("./sample.sh", str(tmp_path / "run"))
    assert run.known_issues == tmp_path / "known.yml" and run.planning_kinds == {"morning"}
    assert run.disturbances["kill"].restarts and run.disturbances["kill"].at_fraction == 0.5
    assert settings.main([str(path), "--check"]) == 0  # the planner wrote the plan
    (start, end), *_ = run.awake()
    first = conductor.load_passes(run.plan)[0]
    assert first["start"] - start == dt.timedelta(seconds=60) and end - first[
        "end"
    ] == dt.timedelta(seconds=30)
    for wrong in (
        {"typo": 1},
        {"tests": {"morning": {"command": ["x"]}}},
        {"tests": {"default": {"command": ["x", "{nope}"]}}},
        {"tests": {"default": {"command": "x"}}},
        {"power": {"on": ["x"]}},
        {"stress": "missing.yml"},
    ):
        path.write_text(yaml.safe_dump({**data, **wrong}))
        with pytest.raises(conductor.ConductError):
            settings.load(path)
        assert settings.main([str(path), "--check"]) == 2
