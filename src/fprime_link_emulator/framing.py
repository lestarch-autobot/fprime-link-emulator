"""Split a byte stream into units: frames, unframed runs, or raw chunks.

Raw mode needs nothing but this module. The frame-aware modes do not parse frames or
packets themselves: every frame is found, checked and taken apart by the framing classes
of ``fprime-gds`` (``fprime_gds.common.communication``). The deframers here only feed
those classes and map what they consumed back onto the bytes of the stream, so that the
concatenation of all emitted units always equals the input.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import gds

FRAME = "frame"
UNFRAMED = "unframed"
RAW = "raw"


@dataclass(frozen=True)
class Unit:
    """One indivisible piece of traffic; faults apply to whole units.

    ``types`` lists the packet type of every packet a frame carries, in order.
    """

    data: bytes
    kind: str
    types: tuple[int, ...] = ()


class RawUnitizer:
    """Raw mode: every received chunk is one unit."""

    pending_bytes = 0

    def feed(self, data: bytes, now: float) -> list[Unit]:
        return [Unit(bytes(data), RAW)] if data else []

    def flush_stale(self, now: float) -> list[Unit]:
        return []

    def flush_all(self) -> list[Unit]:
        return []

    def touch(self, now: float) -> None:
        pass


class Deframer:
    """Buffers a stream for an fprime-gds deframer and never withholds bytes indefinitely.

    Bytes fprime-gds discards are emitted as unframed units. Bytes it is still waiting on
    are released as unframed once they are older than the frame timeout.
    """

    def __init__(self, frame_timeout_s: float = 1.0) -> None:
        self._timeout = frame_timeout_s
        self._buffer = b""
        self._pending_since = 0.0

    def _parse(self, data: bytes) -> tuple[list[Unit], bytes]:
        """Units found in ``data`` and the bytes left waiting for more."""
        raise NotImplementedError

    @property
    def pending_bytes(self) -> int:
        return len(self._buffer)

    def feed(self, data: bytes, now: float) -> list[Unit]:
        was_empty = not self._buffer
        units, self._buffer = self._parse(self._buffer + bytes(data))
        if units or was_empty:
            self._pending_since = now
        return _merge_unframed(units)

    def touch(self, now: float) -> None:
        """Restart the stale timer, e.g. after reading was paused for back-pressure."""
        self._pending_since = now

    def flush_stale(self, now: float) -> list[Unit]:
        """Release an incomplete frame that has waited longer than the frame timeout."""
        if not self._buffer or now - self._pending_since < self._timeout:
            return []
        self._pending_since = now
        return self.flush_all()

    def flush_all(self) -> list[Unit]:
        """Release everything buffered, e.g. because the source disconnected."""
        stale, self._buffer = self._buffer, b""
        return [Unit(stale, UNFRAMED)] if stale else []


def _merge_unframed(units: list[Unit]) -> list[Unit]:
    merged: list[Unit] = []
    for unit in units:
        if unit.kind == UNFRAMED and merged and merged[-1].kind == UNFRAMED:
            merged[-1] = Unit(merged[-1].data + unit.data, UNFRAMED)
        else:
            merged.append(unit)
    return merged


class FprimeDeframer(Deframer):
    """F Prime protocol frames, delimited by fprime-gds ``FpFramerDeframer``."""

    def __init__(self, frame_timeout_s: float = 1.0) -> None:
        super().__init__(frame_timeout_s)
        self._deframer = gds.fprime_framer()

    def _parse(self, data: bytes) -> tuple[list[Unit], bytes]:
        units: list[Unit] = []
        view = memoryview(data)
        while True:
            packet, rest, discarded = self._deframer.deframe(view, no_copy=True)
            skipped = len(discarded)
            if skipped:
                units.append(Unit(bytes(view[:skipped]), UNFRAMED))
            if packet is None:
                return units, bytes(rest)
            frame = bytes(view[skipped : len(view) - len(rest)])
            units.append(Unit(frame, FRAME, gds.descriptor_types(packet)))
            view = rest


class TmDeframer(Deframer):
    """CCSDS TM transfer frames, checked and reassembled by fprime-gds.

    ``SpaceDataLinkFramerDeframer`` validates one fixed-size frame at a time and
    ``SpacePacketSplitterFramerDeframer`` splits the space packets it completes; a packet
    spanning frames is therefore counted with the frame that completes it.
    """

    def __init__(
        self,
        frame_size: int = 1024,
        spacecraft_id: int = 0x44,
        virtual_channel_id: int = 1,
        frame_timeout_s: float = 1.0,
    ) -> None:
        super().__init__(frame_timeout_s)
        self._frame_size = frame_size
        self._deframer = gds.space_data_link_framer(spacecraft_id, virtual_channel_id, frame_size)
        self._splitter = gds.space_packet_splitter()

    def _parse(self, data: bytes) -> tuple[list[Unit], bytes]:
        units: list[Unit] = []
        position = 0
        size = self._frame_size
        while len(data) - position >= size:
            window = data[position : position + size]
            packets, rest, _ = self._deframer.deframe(window, no_copy=True)
            if len(rest):
                # Not a valid frame here: fprime-gds moved on by one byte
                units.append(Unit(window[:1], UNFRAMED))
                position += 1
                continue
            types = gds.space_packet_types(self._splitter, packets) if packets else ()
            units.append(Unit(window, FRAME, types))
            position += size
        return units, data[position:]
