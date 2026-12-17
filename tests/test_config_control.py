import io
import json

import pytest

from fprime_link_emulator.cli import _parser, build_config
from fprime_link_emulator.config import ConfigError, EmulatorConfig, load_config, parse_setting
from fprime_link_emulator.control import CommandInterpreter
from fprime_link_emulator.core import EmulatorCore
from fprime_link_emulator.eventlog import EventLog

YAML = """
flight: {mode: connect, host: 10.0.0.2, port: 50000}
ground: {mode: listen, host: 0.0.0.0, port: 50050}
control: {port: 0}
mode: raw
seed: 42
uplink: {rate_bps: 1000, closed_action: hold, drop_burst_max: 7}
downlink: {rate_bps: 2000000, latency_s: 0.25, drop_prob: 0.01, target_types: [TELEM, 2]}
schedule:
  repeat_period_s: 60
  windows: [{start_s: 0, duration_s: 20}]
"""


def test_defaults():
    config = EmulatorConfig()
    assert (config.flight.mode, config.flight.port) == ("listen", 50001)
    assert (config.ground.mode, config.ground.port) == ("connect", 50000)
    assert config.mode == "raw" and config.uplink.rate_bps == 0


def test_control_channel_defaults_to_loopback():
    assert EmulatorConfig().control.host == "127.0.0.1"


def test_yaml_and_json_load_identically(tmp_path):
    import yaml

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text(YAML)
    json_path = tmp_path / "c.json"
    json_path.write_text(json.dumps(yaml.safe_load(YAML)))
    from_yaml, from_json = load_config(yaml_path), load_config(json_path)
    assert from_yaml == from_json
    assert from_yaml.flight.mode == "connect" and from_yaml.ground.port == 50050
    assert from_yaml.seed == 42 and from_yaml.mode == "raw"
    assert from_yaml.uplink.closed_action == "hold"
    assert from_yaml.uplink.drop_burst_max == 7
    assert from_yaml.downlink.target_types == (1, 2)
    assert from_yaml.schedule["repeat_period_s"] == 60


@pytest.mark.parametrize(
    "document",
    [
        "bogus: 1",
        "mode: tcp",
        "seed: -1",
        "uplink: {rate_bps: -5}",
        "uplink: {drop_prob: 1.5}",
        "uplink: {closed_action: maybe}",
        "uplink: {nope: 1}",
        "downlink: {target_types: [NOT_A_TYPE]}",
        "flight: {mode: listen, port: 70000}",
        "uplink: {rate_bps: true}",
        "uplink: {rate_bps: .nan}",
        "- 1",
        "{unterminated",
    ],
)
def test_invalid_config_rejected(tmp_path, document):
    path = tmp_path / "c.yaml"
    path.write_text(document)
    with pytest.raises(ConfigError):
        load_config(path)


def test_missing_file_is_config_error(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "absent.yaml")


def test_parse_setting_from_text():
    assert parse_setting("rate_bps", "9600") == 9600
    assert parse_setting("target_types", "TELEM,log, 7") == (1, 2, 7)
    assert parse_setting("target_types", "none") == ()
    with pytest.raises(ConfigError):
        parse_setting("burst_bytes", "0")
    with pytest.raises(ConfigError):
        parse_setting("drop_burst_max", "0")


def test_cli_overrides_config(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(YAML)
    args = _parser().parse_args(
        ["-c", str(path), "--flight", "listen:127.0.0.1:1234", "--seed", "9",
         "--control", "off", "--log-file", "none", "--schedule", "s.yaml"]
    )  # fmt: skip
    config = build_config(args)
    assert (config.flight.mode, config.flight.port) == ("listen", 1234)
    assert config.seed == 9 and not config.control.enabled and config.log_file is None
    assert config.schedule is None and config.schedule_file == "s.yaml"
    with pytest.raises(ConfigError):
        build_config(_parser().parse_args(["--ground", "nonsense"]))


# ---- command interpreter ----------------------------------------------------------


class Harness:
    def __init__(self):
        self.now = 100.0
        self.stream = io.StringIO()
        self.core = EmulatorCore(EmulatorConfig(), EventLog(self.stream))
        self.changes = 0
        self.stopped = False
        self.interpreter = CommandInterpreter(
            self.core,
            clock=lambda: self.now,
            on_change=self._change,
            on_shutdown=self._stop,
            connections=lambda: {"flight": {"connected": False}},
        )

    def _change(self):
        self.changes += 1

    def _stop(self):
        self.stopped = True

    def __call__(self, line):
        reply = self.interpreter.execute(line)
        json.dumps(reply)
        return reply

    def events(self):
        return [json.loads(line) for line in self.stream.getvalue().splitlines()]


def test_set_and_get_each_direction_independently():
    h = Harness()
    assert h("set downlink.rate_bps 9600")["ok"]
    assert h("get downlink.rate_bps")["value"] == 9600
    assert h("get uplink.rate_bps")["value"] == 0
    assert h("set both.latency_s 0.5")["directions"] == ["uplink", "downlink"]
    assert h.core.settings["uplink"].latency_s == 0.5
    assert h.core.config.downlink.latency_s == 0.5
    assert h.changes == 2


@pytest.mark.parametrize(
    "key,value,expected",
    [
        ("burst_bytes", "100", 100),
        ("jitter_s", "0.1", 0.1),
        ("drop_prob", "0.25", 0.25),
        ("drop_burst_max", "6", 6),
        ("corrupt_prob", "1", 1),
        ("corrupt_bits", "4", 4),
        ("ber", "1e-6", 1e-6),
        ("closed_action", "hold", "hold"),
    ],
)
def test_every_setting_is_commandable(key, value, expected):
    h = Harness()
    assert h(f"set uplink.{key} {value}")["ok"]
    assert h(f"get uplink.{key}")["value"] == expected


def test_target_types_by_name():
    h = Harness()
    assert h("set downlink.target_types TELEM, LOG")["ok"]
    assert h.core.settings["downlink"].target_types == (1, 2)
    assert h("set downlink.target_types none")["ok"]
    assert h.core.settings["downlink"].target_types == ()


@pytest.mark.parametrize(
    "line",
    [
        "",
        "frobnicate",
        "set",
        "set downlink.rate_bps",
        "set downlink.rate_bps fast",
        "set downlink.rate_bps -1",
        "set sideways.rate_bps 1",
        "set downlink.bogus 1",
        "get both.rate_bps",
        "get downlink",
        "window",
        "window ajar",
        "window open -1",
        "window open 1 2",
        "schedule",
        "schedule load",
        "schedule load /nonexistent/file.yaml",
        "seed",
        "seed x",
        "stats",
        "stats clear",
        "status now",
        "_cmd_status",
    ],
)
def test_bad_commands_fail_without_changing_state(line):
    h = Harness()
    before = h("status")
    reply = h(line)
    assert reply["ok"] is False and reply["error"]
    assert h("status") == before
    assert h.changes == 0


def test_window_open_close_auto_and_timed():
    h = Harness()
    assert h("window close")["window"] == {
        "open": False, "flight_link": "up", "source": "override", "next_change_in_s": None,
        "schedule": None,
    }  # fmt: skip
    assert h("window open 5")["window"]["next_change_in_s"] == 5
    h("window close 5")
    h.now += 5
    assert h("status")["window"]["open"] is True
    h("window close")
    assert h("window auto")["window"]["source"] == "default"


def test_schedule_load_show_clear(tmp_path):
    h = Harness()
    path = tmp_path / "sched.json"
    path.write_text(json.dumps({"windows": [{"start_s": 10, "duration_s": 5}]}))
    reply = h(f"schedule load {path}")
    assert reply["ok"] and reply["window"]["open"] is False
    assert reply["window"]["next_change_in_s"] == 10  # epoch is load time
    h.now += 12
    assert h("schedule show")["window"]["open"] is True
    assert h("schedule clear")["window"]["schedule"] is None


def test_bad_schedule_keeps_previous(tmp_path):
    h = Harness()
    good = tmp_path / "good.yaml"
    good.write_text("windows: [{start_s: 1, duration_s: 1}]")
    bad = tmp_path / "bad.yaml"
    bad.write_text("windows: [{start_s: 1}]")
    h(f"schedule load {good}")
    assert h(f"schedule load {bad}")["ok"] is False
    assert len(h("status")["window"]["schedule"]["windows"]) == 1


def test_seed_reseeds_faults_and_schedule(tmp_path):
    h = Harness()
    path = tmp_path / "s.yaml"
    path.write_text(
        "windows: [{start_s: 50, duration_s: 10, start_jitter_s: 40}]\nrepeat_period_s: 200"
    )
    h(f"schedule load {path}")
    first = h.core.window.schedule.intervals(0)
    assert h("seed 99") == {"ok": True, "seed": 99}
    assert h("status")["seed"] == 99
    assert h.core.window.schedule.intervals(0) != first
    assert h.core.window.schedule.epoch == 100.0
    h.core.settings["downlink"].drop_prob = 0.5

    def run():
        h("seed 5")
        shaper = h.core.shapers["downlink"]
        for index in range(64):
            shaper.ingest(bytes([index]) * 4, h.now)
        return b"".join(shaper.poll(h.now, True)[0])

    assert run() == run()


def test_status_counters_and_reset():
    h = Harness()
    h.core.shapers["uplink"].ingest(b"\x00" * 10, h.now)
    h.core.shapers["uplink"].tick(h.now + 5)
    h.core.shapers["uplink"].poll(h.now + 5, True)
    status = h("status")
    assert status["uplink"]["counters"]["forwarded_bytes"] == 10
    assert status["uplink"]["counters"]["by_type"]["RAW"]["forwarded"] == 1
    assert status["downlink"]["counters"]["rx_bytes"] == 0
    assert status["connections"] == {"flight": {"connected": False}}
    assert h("stats reset")["ok"]
    assert h("status")["uplink"]["counters"]["forwarded_bytes"] == 0


def test_commands_are_logged_but_queries_are_not():
    h = Harness()
    h("status")
    h("get uplink.ber")
    h("set uplink.ber 0.1")
    h("set uplink.ber 7")
    h("seed 3")
    events = h.events()
    assert [(e["event"], e.get("ok")) for e in events] == [
        ("command", True), ("command", False), ("seed", None), ("command", True),
    ]  # fmt: skip
    assert events[0]["line"] == "set uplink.ber 0.1"


def test_shutdown_and_help():
    h = Harness()
    assert "status" in h("help")["commands"]
    assert h("shutdown")["ok"] and h.stopped


def test_event_log_record_format():
    stream = io.StringIO()
    ticks = iter([10.0, 12.5])
    log = EventLog(stream, monotonic=lambda: next(ticks))
    log.event("window", state="open")
    record = json.loads(stream.getvalue())
    assert record["t"] == 2.5 and record["event"] == "window" and record["state"] == "open"
    assert record["time"].endswith("+00:00")


def test_event_log_can_skip_forwards():
    stream = io.StringIO()
    log = EventLog(stream, log_forwards=False)
    log.event("forward", "uplink", bytes=1)
    log.event("drop", "uplink", bytes=1)
    assert [json.loads(line)["event"] for line in stream.getvalue().splitlines()] == ["drop"]
