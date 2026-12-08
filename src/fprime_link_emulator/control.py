"""Control channel: command interpreter and line-oriented socket server."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

from .config import (
    DIRECTIONS,
    SETTING_KEYS,
    ConfigError,
    ControlConfig,
    _integer,
    _number,
    parse_setting,
)
from .core import EmulatorCore

MAX_LINE_BYTES = 4096

HELP = [
    "status",
    "get <uplink|downlink>.<key>",
    "set <uplink|downlink|both>.<key> <value>",
    "window open|close [seconds]",
    "window auto",
    "schedule load <file>",
    "schedule clear",
    "schedule show",
    "seed <integer>",
    "stats reset",
    "help",
    "shutdown",
]


class CommandInterpreter:
    """Executes one text command against the core and returns a JSON-serialisable reply.

    A rejected command raises nothing and changes nothing: the reply is
    ``{"ok": false, "error": ...}``.
    """

    def __init__(
        self,
        core: EmulatorCore,
        clock: Callable[[], float],
        on_change: Callable[[], None] = lambda: None,
        on_shutdown: Callable[[], None] = lambda: None,
        connections: Callable[[], dict[str, Any]] = dict,
    ) -> None:
        self._core = core
        self._clock = clock
        self._on_change = on_change
        self._on_shutdown = on_shutdown
        self._connections = connections

    def execute(self, line: str) -> dict[str, Any]:
        words = line.split()
        if not words:
            return _error("empty command; try 'help'")
        verb = words[0].lower()
        handler = getattr(self, f"_cmd_{verb}", None)
        if handler is None:
            return _error(f"unknown command {words[0]!r}; try 'help'")
        try:
            reply = handler(words[1:])
        except ConfigError as error:
            reply = _error(str(error))
        if verb not in ("status", "get", "help"):
            self._core.log.event("command", line=" ".join(words), ok=reply["ok"])
            if reply["ok"]:
                self._on_change()
        return reply

    def _cmd_help(self, args: list[str]) -> dict[str, Any]:
        _expect(args, 0, "help")
        return {"ok": True, "commands": HELP, "settings": list(SETTING_KEYS)}

    def _cmd_status(self, args: list[str]) -> dict[str, Any]:
        _expect(args, 0, "status")
        status = self._core.status(self._clock())
        status["connections"] = self._connections()
        return {"ok": True, **status}

    def _cmd_get(self, args: list[str]) -> dict[str, Any]:
        _expect(args, 1, "get <uplink|downlink>.<key>")
        directions, key = _target(args[0], allow_both=False)
        return {"ok": True, "value": self._core.settings[directions[0]].as_dict()[key]}

    def _cmd_set(self, args: list[str]) -> dict[str, Any]:
        if len(args) < 2:
            raise ConfigError("usage: set <uplink|downlink|both>.<key> <value>")
        directions, key = _target(args[0], allow_both=True)
        value = parse_setting(key, " ".join(args[1:]))
        for direction in directions:
            setattr(self._core.settings[direction], key, value)
        shown = self._core.settings[directions[0]].as_dict()[key]
        return {"ok": True, "directions": directions, "key": key, "value": shown}

    def _cmd_window(self, args: list[str]) -> dict[str, Any]:
        usage = "window open|close [seconds] | window auto"
        if not args:
            raise ConfigError(f"usage: {usage}")
        action = args[0].lower()
        now = self._clock()
        if action == "auto":
            _expect(args, 1, usage)
            self._core.window.clear_override()
        elif action in ("open", "close"):
            if len(args) > 2:
                raise ConfigError(f"usage: {usage}")
            duration = _number("seconds", args[1], 0) if len(args) == 2 else None
            self._core.window.set_override(action == "open", now, duration)
        else:
            raise ConfigError(f"usage: {usage}")
        return {"ok": True, "window": self._core.window.status(now)}

    def _cmd_schedule(self, args: list[str]) -> dict[str, Any]:
        usage = "schedule load <file> | schedule clear | schedule show"
        if not args:
            raise ConfigError(f"usage: {usage}")
        action = args[0].lower()
        now = self._clock()
        if action == "load":
            if len(args) < 2:
                raise ConfigError(f"usage: {usage}")
            self._core.load_schedule_file(" ".join(args[1:]), now)
        elif action == "clear":
            _expect(args, 1, usage)
            self._core.clear_schedule()
        elif action == "show":
            _expect(args, 1, usage)
        else:
            raise ConfigError(f"usage: {usage}")
        return {"ok": True, "window": self._core.window.status(now)}

    def _cmd_seed(self, args: list[str]) -> dict[str, Any]:
        _expect(args, 1, "seed <integer>")
        seed = _integer("seed", args[0], 0)
        self._core.set_seed(seed, self._clock())
        return {"ok": True, "seed": seed}

    def _cmd_stats(self, args: list[str]) -> dict[str, Any]:
        if [arg.lower() for arg in args] != ["reset"]:
            raise ConfigError("usage: stats reset")
        self._core.reset_stats()
        return {"ok": True}

    def _cmd_shutdown(self, args: list[str]) -> dict[str, Any]:
        _expect(args, 0, "shutdown")
        self._on_shutdown()
        return {"ok": True}


def _error(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}


def _expect(args: list[str], count: int, usage: str) -> None:
    if len(args) != count:
        raise ConfigError(f"usage: {usage}")


def _target(text: str, allow_both: bool) -> tuple[list[str], str]:
    direction, dot, key = text.partition(".")
    direction = direction.lower()
    allowed = DIRECTIONS + (("both",) if allow_both else ())
    if not dot or direction not in allowed:
        raise ConfigError(f"expected <{'|'.join(allowed)}>.<key>, got {text!r}")
    if key not in SETTING_KEYS:
        raise ConfigError(f"unknown setting {key!r}; expected one of {', '.join(SETTING_KEYS)}")
    return (list(DIRECTIONS) if direction == "both" else [direction]), key


class ControlServer:
    """Serves the command interpreter over TCP or a Unix socket, one JSON reply per line."""

    def __init__(self, config: ControlConfig, interpreter: CommandInterpreter) -> None:
        self._config = config
        self._interpreter = interpreter
        self._server: asyncio.AbstractServer | None = None
        self.port: int | None = None
        self._clients: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        if self._config.unix_socket:
            self._server = await asyncio.start_unix_server(
                self._serve, self._config.unix_socket, limit=MAX_LINE_BYTES
            )
        else:
            self._server = await asyncio.start_server(
                self._serve, self._config.host, self._config.port, limit=MAX_LINE_BYTES
            )
            self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            for writer in list(self._clients):
                writer.close()
            await self._server.wait_closed()
            self._server = None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients.add(writer)
        try:
            while True:
                try:
                    raw = await reader.readuntil(b"\n")
                except asyncio.IncompleteReadError as error:
                    raw = error.partial
                    if not raw.strip():
                        break
                except asyncio.LimitOverrunError:
                    writer.write(_encode(_error(f"command longer than {MAX_LINE_BYTES} bytes")))
                    break
                try:
                    line = raw.decode("utf-8")
                except UnicodeDecodeError:
                    reply = _error("command is not valid UTF-8")
                else:
                    if not line.strip():
                        continue
                    reply = self._interpreter.execute(line)
                writer.write(_encode(reply))
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            self._clients.discard(writer)
            writer.close()


def _encode(reply: dict[str, Any]) -> bytes:
    return json.dumps(reply, separators=(",", ":")).encode("utf-8") + b"\n"
