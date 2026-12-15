"""Rate limiting, seeded fault decisions and the per-direction shaping queue.

Nothing here touches sockets or the wall clock: callers pass the current time in seconds
on a monotonic clock. Identical seed, settings, input and times give identical output.
"""

from __future__ import annotations

import math
import random
from collections import deque
from itertools import islice
from typing import Protocol

from .config import DirectionSettings
from .eventlog import EventLog
from .framing import FRAME, Unit
from .stats import DirectionStats, unit_type_names


class Unitizer(Protocol):
    pending_bytes: int

    def feed(self, data: bytes, now: float) -> list[Unit]: ...
    def flush_stale(self, now: float) -> list[Unit]: ...
    def flush_all(self) -> list[Unit]: ...
    def touch(self, now: float) -> None: ...


_TOKEN_EPSILON = 1e-6  # bytes; absorbs floating-point refill error
_MIN_WAIT_S = 1e-6


class TokenBucket:
    """Token bucket in bytes, filled at ``rate_bps / 8`` bytes per second up to the burst.

    A unit is ready once the bucket holds ``min(size, burst)`` tokens; sending it removes
    ``size`` tokens, so a unit larger than the burst leaves the bucket in debt and the
    long-run rate still holds. A rate of 0 disables the limit.
    """

    def __init__(self, rate_bps: float, burst_bytes: int, now: float = 0.0) -> None:
        self._rate = rate_bps / 8.0
        self._burst = float(burst_bytes)
        self._tokens = self._burst
        self._last = now

    def configure(self, rate_bps: float, burst_bytes: int, now: float) -> None:
        self._refill(now)
        self._rate = rate_bps / 8.0
        self._burst = float(burst_bytes)
        self._tokens = min(self._tokens, self._burst)

    def _refill(self, now: float) -> None:
        if now > self._last:
            self._tokens = min(self._burst, self._tokens + (now - self._last) * self._rate)
            self._last = now

    def delay_until_ready(self, size: int, now: float) -> float:
        """Seconds until a unit of ``size`` bytes may be sent; 0 when it may go now."""
        if self._rate <= 0:
            return 0.0
        self._refill(now)
        missing = min(float(size), self._burst) - self._tokens
        if missing <= _TOKEN_EPSILON:
            return 0.0
        # Never shorter than the clock can resolve, or the caller would spin
        return max(missing / self._rate, _MIN_WAIT_S)

    def consume(self, size: int, now: float) -> None:
        if self._rate > 0:
            self._refill(now)
            self._tokens -= size


def flip_bits(data: bytes, positions: list[int]) -> bytes:
    """Return ``data`` with the given bit positions inverted (bit 0 = MSB of byte 0)."""
    mutable = bytearray(data)
    for position in positions:
        mutable[position >> 3] ^= 0x80 >> (position & 7)
    return bytes(mutable)


class FaultInjector:
    """Seeded drop, corruption and jitter decisions for one direction.

    Each fault kind draws from its own generator, derived from the seed, the direction and
    the kind, so enabling one fault does not change the decisions of another.
    """

    def __init__(self, direction: str, settings: DirectionSettings, seed: int) -> None:
        self._direction = direction
        self._settings = settings
        self.reseed(seed)

    def reseed(self, seed: int) -> None:
        def generator(kind: str) -> random.Random:
            return random.Random(f"{seed}/{self._direction}/{kind}")

        self._drop = generator("drop")
        self._burst = generator("burst")
        self._burst_left = 0
        self._corrupt = generator("corrupt")
        self._ber = generator("ber")
        self._jitter = generator("jitter")
        self._ber_rate = 0.0
        self._ber_gap = 0

    def targets(self, unit: Unit) -> bool:
        """True when drop and corruption apply to this unit."""
        types = self._settings.target_types
        return not types or (unit.kind == FRAME and any(t in types for t in unit.types))

    def drops(self) -> str | None:
        """Reason this unit is dropped (``random`` starts a burst, ``burst`` continues it), or None.

        A drop begins a burst of 1 to ``drop_burst_max`` consecutive units, the length drawn
        from its own generator: a maximum of 1 leaves the drop decisions unchanged. Units
        inside a burst take no draw from the drop generator. A burst has no time limit: it
        ends on a unit that arrives while ``drop_prob`` is 0, and on a reseed.
        """
        settings = self._settings
        if settings.drop_prob <= 0:
            self._burst_left = 0
            return None
        # A maximum lowered in the middle of a burst shortens it
        self._burst_left = min(self._burst_left, settings.drop_burst_max - 1)
        if self._burst_left > 0:
            self._burst_left -= 1
            return "burst"
        if self._drop.random() >= settings.drop_prob:
            return None
        if settings.drop_burst_max > 1:
            self._burst_left = self._burst.randint(1, settings.drop_burst_max) - 1
        return "random"

    def corruption(self, size: int) -> list[int]:
        """Bit positions to invert in a unit of ``size`` bytes (possibly empty)."""
        bits = size * 8
        positions: set[int] = set()
        settings = self._settings
        if settings.corrupt_prob > 0 and self._corrupt.random() < settings.corrupt_prob:
            positions.update(self._corrupt.sample(range(bits), min(settings.corrupt_bits, bits)))
        if settings.ber > 0:
            if settings.ber != self._ber_rate:
                self._ber_rate = settings.ber
                self._ber_gap = self._next_ber_gap()
            # The gap to the next bit error carries across units: errors are per stream bit
            position = self._ber_gap
            while position < bits:
                positions.symmetric_difference_update((position,))
                position += 1 + self._next_ber_gap()
            self._ber_gap = position - bits
        return sorted(positions)

    def _next_ber_gap(self) -> int:
        if self._ber_rate >= 1:
            return 0
        return int(math.log(1.0 - self._ber.random()) / math.log1p(-self._ber_rate))

    def delay(self) -> float:
        settings = self._settings
        delay = settings.latency_s
        if settings.jitter_s > 0:
            delay += self._jitter.uniform(-settings.jitter_s, settings.jitter_s)
        return max(0.0, delay)


class DirectionShaper:
    """Shaping queue of one direction: unitize, fault, delay, gate on the window, rate limit."""

    def __init__(
        self,
        direction: str,
        settings: DirectionSettings,
        unitizer: Unitizer,
        seed: int = 0,
        buffer_limit_bytes: int = 1 << 20,
        stats: DirectionStats | None = None,
        log: EventLog | None = None,
        raw_unit_bytes: int = 1024,
    ) -> None:
        self._raw_unit_bytes = raw_unit_bytes
        self.direction = direction
        self.settings = settings
        self.stats = stats if stats is not None else DirectionStats()
        self._unitizer = unitizer
        self._log = log if log is not None else EventLog()
        self._faults = FaultInjector(direction, settings, seed)
        self._buffer_limit = buffer_limit_bytes
        self._bucket = TokenBucket(settings.rate_bps, settings.burst_bytes)
        self._bucket_key = (settings.rate_bps, settings.burst_bytes)
        self._queue: deque[tuple[float, Unit]] = deque()
        self._queued_bytes = 0
        self._last_release = -math.inf
        self._held_marked = 0

    @property
    def queued_bytes(self) -> int:
        return self._queued_bytes

    @property
    def queued_units(self) -> int:
        return len(self._queue)

    @property
    def pending_bytes(self) -> int:
        """Bytes of an incomplete frame waiting in the unitizer."""
        return self._unitizer.pending_bytes

    @property
    def full(self) -> bool:
        """True when the caller must stop reading the source (back-pressure)."""
        return self._queued_bytes + self._unitizer.pending_bytes >= self._buffer_limit

    def reseed(self, seed: int) -> None:
        self._faults.reseed(seed)

    def resume(self, now: float) -> None:
        """Tell the shaper that reading resumed after a back-pressure pause."""
        self._unitizer.touch(now)

    def ingest(self, data: bytes, now: float) -> None:
        """Accept bytes read from the source."""
        for unit in self._unitizer.feed(data, now):
            self._admit_split(unit, now)

    def _admit_split(self, unit: Unit, now: float) -> None:
        """Admit a unit; bytes outside frames are cut into units of bounded size.

        Without the cut one large read would be a single unit, which the rate limiter
        sends whole and a drop or a closed window loses whole.
        """
        size = self._raw_unit_bytes
        if unit.kind == FRAME or len(unit.data) <= size:
            self._admit(unit, now)
            return
        for offset in range(0, len(unit.data), size):
            self._admit(Unit(unit.data[offset : offset + size], unit.kind), now)

    def tick(self, now: float) -> None:
        """Release a stale partial frame, if any."""
        for unit in self._unitizer.flush_stale(now):
            self._admit_split(unit, now)

    def source_closed(self, now: float) -> None:
        """The source disconnected: a partial frame can no longer complete."""
        for unit in self._unitizer.flush_all():
            self._admit_split(unit, now)

    def _admit(self, unit: Unit, now: float) -> None:
        self.stats.count(unit, "rx")
        if self._faults.targets(unit):
            reason = self._faults.drops()
            if reason is not None:
                self.stats.count(unit, "dropped")
                self._log_unit("drop", unit, reason=reason)
                return
            positions = self._faults.corruption(len(unit.data))
            if positions:
                unit = Unit(flip_bits(unit.data, positions), unit.kind, unit.types)
                self.stats.count_corrupted(unit, len(positions))
                self._log_unit("corrupt", unit, bit_count=len(positions), bits=positions[:16])
        # Release times never decrease, so jitter cannot reorder the stream
        release = max(self._last_release, now + self._faults.delay())
        self._last_release = release
        self._queue.append((release, unit))
        self._queued_bytes += len(unit.data)

    def poll(self, now: float, window_open: bool) -> tuple[list[bytes], float | None]:
        """Return the data to send now and the time to poll again (None: wait for an event)."""
        settings = self.settings
        key = (settings.rate_bps, settings.burst_bytes)
        if key != self._bucket_key:
            self._bucket.configure(settings.rate_bps, settings.burst_bytes, now)
            self._bucket_key = key
        out: list[bytes] = []
        while self._queue:
            release, unit = self._queue[0]
            if release > now:
                return out, release
            if not window_open:
                if settings.closed_action == "hold":
                    self._mark_held(now)
                    return out, self._next_release_after(now)
                self._pop()
                self.stats.count(unit, "window_discarded")
                self._log_unit("drop", unit, reason="window")
                continue
            wait = self._bucket.delay_until_ready(len(unit.data), now)
            if wait > 0:
                return out, now + wait
            self._bucket.consume(len(unit.data), now)
            self._pop()
            out.append(unit.data)
            self.stats.count(unit, "forwarded")
            self._log_unit("forward", unit)
        return out, None

    def _pop(self) -> None:
        _, unit = self._queue.popleft()
        self._queued_bytes -= len(unit.data)
        if self._held_marked:
            self._held_marked -= 1

    def _mark_held(self, now: float) -> None:
        """Count and log each due unit once while the closed window holds it."""
        for release, unit in islice(self._queue, self._held_marked, None):
            if release > now:
                break
            self._held_marked += 1
            self.stats.count_held()
            self._log_unit("hold", unit, queued_bytes=self._queued_bytes)

    def _next_release_after(self, now: float) -> float | None:
        if self._held_marked < len(self._queue):
            return self._queue[self._held_marked][0]
        return None

    def _log_unit(self, event: str, unit: Unit, **fields: object) -> None:
        self._log.event(
            event,
            self.direction,
            type="+".join(dict.fromkeys(unit_type_names(unit))),
            bytes=len(unit.data),
            **fields,
        )
