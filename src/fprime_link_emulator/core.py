"""Socket-free emulator state: settings, shapers, com window, counters."""

from __future__ import annotations

import time
from typing import Any

from . import __version__
from .config import DIRECTIONS, EmulatorConfig, load_document
from .eventlog import EventLog
from .framing import FprimeDeframer, RawUnitizer, TmDeframer
from .passplan import PassPlanSchedule, is_plan
from .schedule import WindowController, WindowSchedule
from .shaping import DirectionShaper, Unitizer
from .stats import DirectionStats


class EmulatorCore:
    """Everything the control channel can read or change, independent of sockets."""

    def __init__(self, config: EmulatorConfig, log: EventLog | None = None) -> None:
        self.config = config
        self.log = log if log is not None else EventLog()
        self.seed = config.seed
        self.window = WindowController()
        self.wall_clock = time.time  # read by a pass plan only
        self.settings = {direction: getattr(config, direction) for direction in DIRECTIONS}
        self.stats = {direction: DirectionStats() for direction in DIRECTIONS}
        self.shapers = {
            direction: DirectionShaper(
                direction,
                self.settings[direction],
                self._unitizer(direction),
                seed=self.seed,
                buffer_limit_bytes=config.buffer_limit_bytes,
                stats=self.stats[direction],
                log=self.log,
                raw_unit_bytes=config.raw_unit_bytes,
            )
            for direction in DIRECTIONS
        }

    def _unitizer(self, direction: str) -> Unitizer:
        config = self.config
        if config.mode == "raw":
            return RawUnitizer()
        if config.mode == "fprime":
            return FprimeDeframer(frame_timeout_s=config.frame_timeout_s)
        # ccsds: fprime-gds deframes TM transfer frames only, so the uplink stays raw
        if direction == "downlink":
            return TmDeframer(
                frame_size=config.tm_frame_size,
                spacecraft_id=config.spacecraft_id,
                virtual_channel_id=config.virtual_channel_id,
                frame_timeout_s=config.frame_timeout_s,
            )
        return RawUnitizer()

    def load_initial_schedule(self, now: float) -> None:
        if self.config.schedule is not None:
            self.load_schedule(self.config.schedule, now, source="configuration")
        elif self.config.schedule_file is not None:
            self.load_schedule_file(self.config.schedule_file, now)

    def load_schedule_file(self, path: str, now: float) -> None:
        self.load_schedule(load_document(path), now, source=path)

    def load_schedule(self, data: Any, now: float, source: str = "command") -> None:
        """Replace the schedule; its epoch is ``now``. Raises ConfigError, changing nothing.

        A pass plan (a document with ``pass_plan``) is a schedule of wall-clock passes."""
        schedule: WindowSchedule | PassPlanSchedule
        if is_plan(data):
            schedule = PassPlanSchedule.from_dict(data, lambda: self.wall_clock())
        else:
            schedule = WindowSchedule.from_dict(data, seed=self.seed, epoch=now)
        self.window.set_schedule(schedule)
        self.log.event("schedule", action="load", source=source, **schedule.as_dict())

    def clear_schedule(self) -> None:
        self.window.set_schedule(None)
        self.log.event("schedule", action="clear")

    def set_seed(self, seed: int, now: float) -> None:
        """Reseed every generator; a loaded schedule is re-resolved from the new seed."""
        self.seed = seed
        for shaper in self.shapers.values():
            shaper.reseed(seed)
        if isinstance(self.window.schedule, WindowSchedule):
            old = self.window.schedule
            self.window.set_schedule(
                WindowSchedule(old.entries, old.repeat_period_s, seed, old.epoch)
            )
        self.log.event("seed", seed=seed)

    def reset_stats(self) -> None:
        for stats in self.stats.values():
            stats.reset()

    def status(self, now: float) -> dict[str, Any]:
        return {
            "version": __version__,
            "mode": self.config.mode,
            "seed": self.seed,
            "window": self.window.status(now),
            **{
                direction: {
                    "settings": self.settings[direction].as_dict(),
                    "queued_bytes": self.shapers[direction].queued_bytes,
                    "queued_units": self.shapers[direction].queued_units,
                    "counters": self.stats[direction].as_dict(),
                }
                for direction in DIRECTIONS
            },
        }
