"""fprime-gds start-up plugin: ``fprime-gds`` launches the emulator in front of its TCP server.

Registered through the ``fprime_gds`` entry point. The plugin is inert until
``--link-emulator-flight`` names the endpoint the flight software uses, so installing this
package does not change a GDS launch.
"""

from __future__ import annotations

import os
import sys

from fprime_gds.executables.apps import GdsApp
from fprime_gds.plugin.definitions import gds_plugin

from .config import ConfigError, EndpointConfig

WILDCARD_ADDRESSES = (None, "", "0.0.0.0", "::")
LOOPBACK = "127.0.0.1"


def ground_endpoint(namespace) -> str | None:
    """The TCP server of the GDS as the ``--ground`` of the emulator; None if it has none."""
    selection = getattr(namespace, "communication_selection", None)
    if selection == "ip":
        address, port = getattr(namespace, "address", None), getattr(namespace, "port", None)
    elif selection == "tcp-fast-server":
        address = getattr(namespace, "tcp_fast_address", None)
        port = getattr(namespace, "tcp_fast_port", None)
    else:
        return None
    if port is None:
        return None
    # A wildcard bind address cannot be connected to
    return f"connect:{LOOPBACK if address in WILDCARD_ADDRESSES else address}:{port}"


@gds_plugin(GdsApp)
class LinkEmulatorApp(GdsApp):
    """Runs ``fprime-link-emulator`` as a process of the GDS launch."""

    def __init__(
        self,
        namespace=None,
        link_emulator_flight=None,
        link_emulator_ground=None,
        link_emulator_config=None,
        link_emulator_mode=None,
        link_emulator_control=None,
    ):
        super().__init__()
        self.flight, self.ground = link_emulator_flight, link_emulator_ground
        self.config, self.mode, self.control = (
            link_emulator_config,
            link_emulator_mode,
            link_emulator_control,
        )

    @classmethod
    def get_name(cls) -> str:
        return "link-emulator"

    @classmethod
    def get_arguments(cls) -> dict:
        return {
            ("--link-emulator-flight",): {
                "dest": "link_emulator_flight",
                "metavar": "MODE:HOST:PORT",
                "default": None,
                "help": "Flight-side endpoint of the link emulator, e.g. listen:127.0.0.1:50001. "
                "The emulator is only started when this is set.",
            },
            ("--link-emulator-ground",): {
                "dest": "link_emulator_ground",
                "metavar": "MODE:HOST:PORT",
                "default": None,
                "help": "Ground-side endpoint of the link emulator [default: connect to the TCP "
                "server of the selected communication adapter]",
            },
            ("--link-emulator-config",): {
                "dest": "link_emulator_config",
                "default": None,
                "help": "YAML or JSON configuration file of the link emulator",
            },
            ("--link-emulator-mode",): {
                "dest": "link_emulator_mode",
                "default": None,
                "help": "Link emulator mode, overriding the configuration file",
            },
            ("--link-emulator-control",): {
                "dest": "link_emulator_control",
                "metavar": "HOST:PORT|unix:PATH|off",
                "default": None,
                "help": "Control channel of the link emulator, overriding the configuration file",
            },
        }

    @classmethod
    def check_arguments(
        cls,
        link_emulator_flight,
        link_emulator_ground,
        link_emulator_config,
        link_emulator_mode,
        link_emulator_control,
    ):
        flight, ground, config = link_emulator_flight, link_emulator_ground, link_emulator_config
        mode, control = link_emulator_mode, link_emulator_control
        try:
            for where, text in (
                ("--link-emulator-flight", flight),
                ("--link-emulator-ground", ground),
            ):
                if text is not None:
                    EndpointConfig.from_text(where, text)
        except ConfigError as error:
            raise ValueError(str(error)) from None
        if flight is None and any(value is not None for value in (ground, config, mode, control)):
            raise ValueError("--link-emulator-* options need --link-emulator-flight")
        if config is not None and not os.path.isfile(config):
            raise ValueError(f"--link-emulator-config: no such file: {config}")

    def get_process_invocation(self, namespace=None) -> list[str]:
        if self.flight is None:
            # Not asked for: a process that exits cleanly keeps the launch untouched
            return [sys.executable, "-c", "pass"]
        ground = self.ground or ground_endpoint(namespace)
        if ground is None:
            raise ValueError(
                "--link-emulator-ground is required: the selected communication adapter "
                "has no TCP server"
            )
        invocation = [sys.executable, "-m", "fprime_link_emulator"]
        invocation += ["--flight", self.flight, "--ground", ground]
        for flag, value in (
            ("--config", self.config),
            ("--mode", self.mode),
            ("--control", self.control),
        ):
            if value is not None:
                invocation += [flag, value]
        dictionary = getattr(namespace, "dictionary", None)
        if dictionary is not None:
            invocation += ["--dictionary", str(dictionary)]
        logs = getattr(namespace, "logs", None)
        if logs is not None:
            invocation += ["--log-file", os.path.join(str(logs), "link-emulator-events.jsonl")]
        return invocation
