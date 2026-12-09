"""The fprime-gds start-up plugin: registration, arguments, and the emulator command line."""

import argparse
import subprocess
import sys

import pytest

pytest.importorskip("fprime_gds")

from fprime_gds.plugin.system import Plugins  # noqa: E402

from fprime_link_emulator.gds_plugin import LinkEmulatorApp, ground_endpoint  # noqa: E402

FLIGHT = "listen:127.0.0.1:50001"


def gds(**values) -> argparse.Namespace:
    defaults = {
        "communication_selection": "ip",
        "address": "0.0.0.0",
        "port": 50000,
        "dictionary": "dict.json",
        "logs": "/logs/link-emulator",
    }
    return argparse.Namespace(**{**defaults, **values})


def option(invocation: list[str], flag: str) -> str:
    return invocation[invocation.index(flag) + 1]


def test_plugin_is_registered_as_a_gds_app():
    names = [plugin.get_name() for plugin in Plugins(["gds_app"]).get_plugins("gds_app")]
    assert "link-emulator" in names


def test_without_flight_endpoint_the_emulator_is_not_started():
    invocation = LinkEmulatorApp().get_process_invocation(gds())
    assert invocation == [sys.executable, "-c", "pass"]


def test_ground_defaults_to_the_ip_adapter_on_loopback():
    invocation = LinkEmulatorApp(link_emulator_flight=FLIGHT).get_process_invocation(gds())
    assert invocation[:3] == [sys.executable, "-m", "fprime_link_emulator"]
    assert option(invocation, "--flight") == FLIGHT
    assert option(invocation, "--ground") == "connect:127.0.0.1:50000"
    assert option(invocation, "--dictionary") == "dict.json"
    assert option(invocation, "--log-file") == "/logs/link-emulator/link-emulator-events.jsonl"
    assert (
        "--config" not in invocation
        and "--mode" not in invocation
        and "--control" not in invocation
    )


def test_ground_follows_the_tcp_fast_server_adapter():
    namespace = gds(
        communication_selection="tcp-fast-server", tcp_fast_address="10.0.0.5", tcp_fast_port=52051
    )
    assert ground_endpoint(namespace) == "connect:10.0.0.5:52051"


def test_explicit_options_are_passed_to_the_emulator():
    app = LinkEmulatorApp(
        link_emulator_flight=FLIGHT,
        link_emulator_ground="listen:127.0.0.1:50002",
        link_emulator_config="link.yml",
        link_emulator_mode="ccsds",
        link_emulator_control="off",
    )
    invocation = app.get_process_invocation(gds(communication_selection="tcp-fast-client"))
    assert option(invocation, "--ground") == "listen:127.0.0.1:50002"
    assert option(invocation, "--config") == "link.yml"
    assert option(invocation, "--mode") == "ccsds"
    assert option(invocation, "--control") == "off"


def test_adapter_without_tcp_server_needs_an_explicit_ground():
    app = LinkEmulatorApp(link_emulator_flight=FLIGHT)
    with pytest.raises(ValueError, match="--link-emulator-ground is required"):
        app.get_process_invocation(gds(communication_selection="uart"))


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({"link_emulator_flight": "listen:50001"}, "expected mode:host:port"),
        ({"link_emulator_flight": FLIGHT, "link_emulator_ground": "dial:h:1"}, "ground"),
        ({"link_emulator_mode": "ccsds"}, "need --link-emulator-flight"),
        ({"link_emulator_flight": FLIGHT, "link_emulator_config": "/no/such.yml"}, "no such file"),
    ],
)
def test_bad_arguments_are_rejected(arguments, message):
    names = ("flight", "ground", "config", "mode", "control")
    full = {f"link_emulator_{name}": None for name in names}
    with pytest.raises(ValueError, match=message):
        LinkEmulatorApp.check_arguments(**{**full, **arguments})


def test_good_arguments_are_accepted(tmp_path):
    config = tmp_path / "link.yml"
    config.write_text("mode: raw\n")
    LinkEmulatorApp.check_arguments(FLIGHT, "connect:127.0.0.1:50000", str(config), "raw", "off")
    LinkEmulatorApp.check_arguments(None, None, None, None, None)


def test_module_runs_as_the_emulator():
    """The plugin starts ``python -m fprime_link_emulator``: the module has to be runnable."""
    result = subprocess.run(
        [sys.executable, "-m", "fprime_link_emulator", "--help"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0
    assert "--flight" in result.stdout
