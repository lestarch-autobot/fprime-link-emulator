"""Command-line entry points: the emulator and its control client."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import socket
import sys

from . import __version__, gds
from .config import (
    LINK_MODES,
    ConfigError,
    EmulatorConfig,
    EndpointConfig,
    _integer,
    load_config,
)
from .proxy import LinkEmulator

DEFAULT_CONTROL = "127.0.0.1:50100"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fprime-link-emulator",
        description="Man-in-the-middle TCP link emulator for F Prime flight-to-ground links. "
        "Command-line options override the configuration file.",
    )
    parser.add_argument("-c", "--config", help="YAML or JSON configuration file")
    parser.add_argument(
        "--flight", metavar="MODE:HOST:PORT", help="flight-side endpoint, e.g. listen:0.0.0.0:50001"
    )
    parser.add_argument(
        "--ground",
        metavar="MODE:HOST:PORT",
        help="ground-side endpoint, e.g. connect:127.0.0.1:50000",
    )
    parser.add_argument(
        "--mode", choices=LINK_MODES, help="raw TCP stream, or frame aware (default raw)"
    )
    parser.add_argument(
        "--dictionary", help="deployment dictionary JSON, for packet types of frame-aware modes"
    )
    parser.add_argument("--seed", help="random seed")
    parser.add_argument(
        "--control", metavar="HOST:PORT|unix:PATH|off", help=f"control channel ({DEFAULT_CONTROL})"
    )
    parser.add_argument("--schedule", metavar="FILE", help="com-window schedule or pass plan file")
    parser.add_argument(
        "--log-file", metavar="FILE", help="event log (JSON lines); 'none' disables"
    )
    parser.add_argument(
        "--no-log-forwards", action="store_true", help="do not log each forwarded unit"
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="only print errors")
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def build_config(args: argparse.Namespace) -> EmulatorConfig:
    if args.dictionary:
        gds.load_dictionary(args.dictionary)
    config = load_config(args.config) if args.config else EmulatorConfig()
    if args.dictionary:
        config.dictionary = args.dictionary
    if args.flight:
        config.flight = EndpointConfig.from_text("--flight", args.flight)
    if args.ground:
        config.ground = EndpointConfig.from_text("--ground", args.ground)
    if args.mode:
        config.mode = args.mode
    if args.seed is not None:
        config.seed = _integer("--seed", args.seed, 0)
    if args.control:
        if args.control == "off":
            config.control.enabled = False
        elif args.control.startswith("unix:"):
            config.control.unix_socket = args.control[len("unix:") :]
        else:
            config.control.host, config.control.port = _host_port("--control", args.control)
    if args.schedule:
        config.schedule, config.schedule_file = None, args.schedule
    if args.log_file:
        config.log_file = None if args.log_file == "none" else args.log_file
    if args.no_log_forwards:
        config.log_forwards = False
    return config


def _host_port(where: str, text: str) -> tuple[str, int]:
    host, colon, port = text.rpartition(":")
    if not colon or not host:
        raise ConfigError(f"{where}: expected host:port, got {text!r}")
    return host, _integer(f"{where} port", port, 0, 65535)


async def _run(config: EmulatorConfig) -> None:
    emulator = LinkEmulator(config)
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, emulator.request_stop)
    await emulator.run()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.ERROR if args.quiet else logging.INFO,
        format="%(asctime)s %(message)s",
        stream=sys.stderr,
    )
    try:
        config = build_config(args)
        logging.getLogger("fprime_link_emulator").info(
            "flight %s %s:%d | ground %s %s:%d | mode %s | seed %d | log %s",
            config.flight.mode,
            config.flight.host,
            config.flight.port,
            config.ground.mode,
            config.ground.host,
            config.ground.port,
            config.mode,
            config.seed,
            config.log_file,
        )
        asyncio.run(_run(config))
    except ConfigError as error:
        print(f"fprime-link-emulator: configuration error: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"fprime-link-emulator: {error}", file=sys.stderr)
        return 1
    return 0


def send_command(control: str, line: str, timeout_s: float = 5.0) -> dict:
    """Send one command to a running emulator and return its decoded reply."""
    if control.startswith("unix:"):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout_s)
        sock.connect(control[len("unix:") :])
    else:
        sock = socket.create_connection(_host_port("--control", control), timeout=timeout_s)
    with sock, sock.makefile("rwb") as stream:
        stream.write(line.strip().encode("utf-8") + b"\n")
        stream.flush()
        reply = stream.readline()
    if not reply:
        raise OSError("control channel closed without a reply")
    return json.loads(reply)


def ctl_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fprime-link-emulator-ctl",
        description="Send a command to a running fprime-link-emulator. "
        "Without a command, read commands from standard input, one per line.",
    )
    parser.add_argument(
        "--control", default=DEFAULT_CONTROL, metavar="HOST:PORT|unix:PATH", help="control channel"
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, help="e.g. set downlink.rate_bps 9600")
    args = parser.parse_args(argv)
    lines = [" ".join(args.command)] if args.command else (line for line in sys.stdin)
    status = 0
    try:
        for line in lines:
            if not line.strip():
                continue
            reply = send_command(args.control, line)
            print(json.dumps(reply, indent=2))
            if not reply.get("ok"):
                status = 1
    except (ConfigError, OSError, ValueError) as error:
        print(f"fprime-link-emulator-ctl: {error}", file=sys.stderr)
        return 1
    return status


if __name__ == "__main__":
    sys.exit(main())
