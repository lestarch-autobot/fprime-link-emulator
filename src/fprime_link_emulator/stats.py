"""Counters per direction and per unit type."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .config import packet_type_name
from .framing import FRAME, Unit

COUNTERS = (
    "rx_bytes",
    "rx_units",
    "forwarded_bytes",
    "forwarded_units",
    "dropped_bytes",
    "dropped_units",
    "window_discarded_bytes",
    "window_discarded_units",
    "corrupted_units",
    "corrupted_bits",
    "held_units",
)
TYPE_COUNTERS = ("rx", "forwarded", "dropped", "window_discarded", "corrupted")


def unit_type_names(unit: Unit) -> list[str]:
    """Counter names of a unit: one per packet in a frame, else the kind of the unit."""
    if unit.kind != FRAME:
        return [unit.kind.upper()]
    return [packet_type_name(ptype) for ptype in unit.types] or ["UNTYPED"]


class DirectionStats:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.counters: dict[str, int] = dict.fromkeys(COUNTERS, 0)
        self.by_type: dict[str, dict[str, int]] = defaultdict(
            lambda: dict.fromkeys(TYPE_COUNTERS, 0)
        )

    def count(self, unit: Unit, what: str) -> None:
        """Count a unit as ``rx``, ``forwarded``, ``dropped`` or ``window_discarded``."""
        self.counters[f"{what}_units"] += 1
        self.counters[f"{what}_bytes"] += len(unit.data)
        for name in unit_type_names(unit):
            self.by_type[name][what] += 1

    def count_corrupted(self, unit: Unit, bits: int) -> None:
        self.counters["corrupted_units"] += 1
        self.counters["corrupted_bits"] += bits
        for name in unit_type_names(unit):
            self.by_type[name]["corrupted"] += 1

    def count_held(self) -> None:
        self.counters["held_units"] += 1

    def as_dict(self) -> dict[str, Any]:
        return {**self.counters, "by_type": {name: dict(c) for name, c in self.by_type.items()}}
