"""Settings, validation and configuration-file loading."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

DIRECTIONS = ("uplink", "downlink")

# ComCfg.Apid in nasa/fprime default/config/ComCfg.fpp
PACKET_TYPES = {
    "COMMAND": 0x00,
    "TELEM": 0x01,
    "LOG": 0x02,
    "FILE": 0x03,
    "PACKETIZED_TLM": 0x04,
    "DP": 0x05,
    "IDLE": 0x06,
    "PARAM": 0x07,
    "HAND": 0xFE,
    "UNKNOWN": 0xFF,
    "SPP_IDLE": 0x7FF,
}
PACKET_TYPE_NAMES = {value: name for name, value in PACKET_TYPES.items()}

CLOSED_ACTIONS = ("discard", "hold")
LINK_MODES = ("fprime", "ccsds", "raw")
ENDPOINT_MODES = ("listen", "connect")


class ConfigError(ValueError):
    """A configuration value or command argument is invalid."""


def packet_type_name(ptype: int) -> str:
    return PACKET_TYPE_NAMES.get(ptype, f"0x{ptype:X}")


def _number(key: str, value: Any, low: float, high: float = math.inf) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"{key}: expected a number, got {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{key}: expected a number, got {value!r}") from None
    if math.isnan(number) or not low <= number <= high:
        bound = f"{low:g}..{high:g}" if high != math.inf else f">= {low:g}"
        raise ConfigError(f"{key}: {value!r} is outside {bound}")
    return number


def _integer(key: str, value: Any, low: int, high: int | None = None) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{key}: expected an integer, got {value!r}")
    try:
        number = int(value, 0) if isinstance(value, str) else int(value)
        if not isinstance(value, str) and number != value:
            raise ValueError
    except (TypeError, ValueError):
        raise ConfigError(f"{key}: expected an integer, got {value!r}") from None
    if number < low or (high is not None and number > high):
        bound = f"{low}..{high}" if high is not None else f">= {low}"
        raise ConfigError(f"{key}: {value!r} is outside {bound}")
    return number


def _boolean(key: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raise ConfigError(f"{key}: expected true or false, got {value!r}")


def _choice(key: str, value: Any, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise ConfigError(f"{key}: {value!r} is not one of {', '.join(choices)}")
    return value


def _packet_types(key: str, value: Any) -> tuple[int, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        text = value.strip()
        items: list[Any] = [] if text.lower() in ("", "none", "all") else text.split(",")
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ConfigError(f"{key}: expected a list of packet types, got {value!r}")
    result = []
    for item in items:
        if isinstance(item, str) and item.strip().upper() in PACKET_TYPES:
            ptype = PACKET_TYPES[item.strip().upper()]
        else:
            try:
                ptype = _integer(key, item.strip() if isinstance(item, str) else item, 0)
            except ConfigError:
                names = ", ".join(PACKET_TYPES)
                raise ConfigError(
                    f"{key}: {item!r} is not a packet type ({names}) or a number"
                ) from None
        if ptype not in result:
            result.append(ptype)
    return tuple(result)


_SETTING_PARSERS = {
    "rate_bps": lambda k, v: _number(k, v, 0),
    "burst_bytes": lambda k, v: _integer(k, v, 1),
    "latency_s": lambda k, v: _number(k, v, 0),
    "jitter_s": lambda k, v: _number(k, v, 0),
    "drop_prob": lambda k, v: _number(k, v, 0, 1),
    "corrupt_prob": lambda k, v: _number(k, v, 0, 1),
    "corrupt_bits": lambda k, v: _integer(k, v, 1),
    "ber": lambda k, v: _number(k, v, 0, 1),
    "closed_action": lambda k, v: _choice(k, v, CLOSED_ACTIONS),
    "target_types": _packet_types,
}
SETTING_KEYS = tuple(_SETTING_PARSERS)


def parse_setting(key: str, value: Any) -> Any:
    """Validate one per-direction setting; raises ConfigError and returns the typed value."""
    parser = _SETTING_PARSERS.get(key)
    if parser is None:
        raise ConfigError(f"unknown setting {key!r}; expected one of {', '.join(SETTING_KEYS)}")
    return parser(key, value)


@dataclass
class DirectionSettings:
    """Shaping settings of one direction. A rate of 0 means unlimited."""

    rate_bps: float = 0.0
    burst_bytes: int = 4096
    latency_s: float = 0.0
    jitter_s: float = 0.0
    drop_prob: float = 0.0
    corrupt_prob: float = 0.0
    corrupt_bits: int = 1
    ber: float = 0.0
    closed_action: str = "discard"
    target_types: tuple[int, ...] = ()

    def set(self, key: str, value: Any) -> None:
        setattr(self, key, parse_setting(key, value))

    def as_dict(self) -> dict[str, Any]:
        result = {key: getattr(self, key) for key in SETTING_KEYS}
        result["target_types"] = [packet_type_name(ptype) for ptype in self.target_types]
        return result

    @classmethod
    def from_dict(cls, where: str, data: Any) -> DirectionSettings:
        settings = cls()
        for key, value in _mapping(where, data).items():
            try:
                settings.set(key, value)
            except ConfigError as error:
                raise ConfigError(f"{where}.{error}") from None
        return settings


@dataclass
class EndpointConfig:
    mode: str
    host: str
    port: int

    @classmethod
    def from_dict(cls, where: str, data: Any, default: EndpointConfig) -> EndpointConfig:
        data = _mapping(where, data)
        _reject_unknown(where, data, ("mode", "host", "port"))
        return cls(
            mode=_choice(f"{where}.mode", data.get("mode", default.mode), ENDPOINT_MODES),
            host=_string(f"{where}.host", data.get("host", default.host)),
            port=_integer(f"{where}.port", data.get("port", default.port), 0, 65535),
        )

    @classmethod
    def from_text(cls, where: str, text: str) -> EndpointConfig:
        """Parse ``mode:host:port``."""
        parts = text.split(":")
        if len(parts) != 3:
            raise ConfigError(f"{where}: expected mode:host:port, got {text!r}")
        mode, host, port = parts
        return cls.from_dict(where, {"mode": mode, "host": host, "port": port}, cls("", "", 0))


@dataclass
class ControlConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 50100
    unix_socket: str | None = None

    @classmethod
    def from_dict(cls, where: str, data: Any) -> ControlConfig:
        data = _mapping(where, data)
        _reject_unknown(where, data, ("enabled", "host", "port", "unix_socket"))
        default = cls()
        unix_socket = data.get("unix_socket")
        return cls(
            enabled=_boolean(f"{where}.enabled", data.get("enabled", default.enabled)),
            host=_string(f"{where}.host", data.get("host", default.host)),
            port=_integer(f"{where}.port", data.get("port", default.port), 0, 65535),
            unix_socket=None
            if unix_socket is None
            else _string(f"{where}.unix_socket", unix_socket),
        )


def _default_flight() -> EndpointConfig:
    return EndpointConfig("listen", "127.0.0.1", 50001)


def _default_ground() -> EndpointConfig:
    return EndpointConfig("connect", "127.0.0.1", 50000)


@dataclass
class EmulatorConfig:
    flight: EndpointConfig = field(default_factory=_default_flight)
    ground: EndpointConfig = field(default_factory=_default_ground)
    control: ControlConfig = field(default_factory=ControlConfig)
    mode: str = "fprime"
    seed: int = 0
    uplink: DirectionSettings = field(default_factory=DirectionSettings)
    downlink: DirectionSettings = field(default_factory=DirectionSettings)
    buffer_limit_bytes: int = 1 << 20
    max_frame_size: int = 65536
    raw_unit_bytes: int = 1024
    tm_frame_size: int = 1024
    spacecraft_id: int = 0x44
    descriptor_bytes: int = 2
    verify_crc: bool = True
    frame_timeout_s: float = 1.0
    reconnect_interval_s: float = 1.0
    propagate_close: bool = False
    log_file: str | None = "link-emulator-events.jsonl"
    log_forwards: bool = True
    schedule: dict[str, Any] | None = None
    schedule_file: str | None = None

    @classmethod
    def from_dict(cls, data: Any) -> EmulatorConfig:
        data = _mapping("configuration", data)
        _reject_unknown("configuration", data, tuple(f.name for f in fields(cls)))
        config = cls()
        if "flight" in data:
            config.flight = EndpointConfig.from_dict("flight", data["flight"], config.flight)
        if "ground" in data:
            config.ground = EndpointConfig.from_dict("ground", data["ground"], config.ground)
        if "control" in data:
            config.control = ControlConfig.from_dict("control", data["control"])
        for direction in DIRECTIONS:
            if direction in data:
                setattr(config, direction, DirectionSettings.from_dict(direction, data[direction]))
        if "mode" in data:
            config.mode = _choice("mode", data["mode"], LINK_MODES)
        if "seed" in data:
            config.seed = _integer("seed", data["seed"], 0)
        for key, low, high in (
            ("buffer_limit_bytes", 1, None),
            ("max_frame_size", 1, 0xFFFFFFFF),
            ("raw_unit_bytes", 1, None),
            ("tm_frame_size", 16, 65536),
            ("spacecraft_id", 0, 0x3FF),
            ("descriptor_bytes", 1, 4),
        ):
            if key in data:
                setattr(config, key, _integer(key, data[key], low, high))
        if "frame_timeout_s" in data:
            config.frame_timeout_s = _number("frame_timeout_s", data["frame_timeout_s"], 0.001)
        if "reconnect_interval_s" in data:
            config.reconnect_interval_s = _number(
                "reconnect_interval_s", data["reconnect_interval_s"], 0.01
            )
        for key in ("verify_crc", "propagate_close", "log_forwards"):
            if key in data:
                setattr(config, key, _boolean(key, data[key]))
        for key in ("log_file", "schedule_file"):
            if key in data:
                value = data[key]
                setattr(config, key, None if value is None else _string(key, value))
        if data.get("schedule") is not None:
            config.schedule = _mapping("schedule", data["schedule"])
        if config.schedule is not None and config.schedule_file is not None:
            raise ConfigError("schedule and schedule_file are mutually exclusive")
        return config


def _mapping(where: str, data: Any) -> dict[str, Any]:
    if data is None:
        return {}
    if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
        raise ConfigError(f"{where}: expected a mapping, got {type(data).__name__}")
    return data


def _string(key: str, value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{key}: expected a non-empty string, got {value!r}")
    return value


def _reject_unknown(where: str, data: dict[str, Any], allowed: tuple[str, ...]) -> None:
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")


def load_document(path: str | Path) -> Any:
    """Read a YAML or JSON document; the suffix ``.json`` selects JSON."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ConfigError(f"{path}: {error.strerror or error}") from None
    try:
        if path.suffix.lower() == ".json":
            return json.loads(text)
        return yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as error:
        raise ConfigError(
            f"{path}: not valid {path.suffix.lstrip('.') or 'YAML'}: {error}"
        ) from None


def load_config(path: str | Path) -> EmulatorConfig:
    try:
        return EmulatorConfig.from_dict(load_document(path))
    except ConfigError as error:
        if str(error).startswith(str(path)):
            raise
        raise ConfigError(f"{path}: {error}") from None
