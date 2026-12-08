"""Split a byte stream into units: frames, unframed runs, or raw chunks.

Three frame formats are recognised, all as used by nasa/fprime:

* F Prime (Svc/FprimeProtocol, ``Svc.Subtopologies.ComFprime``): 4-byte start word
  0xDEADBEEF, 4-byte big-endian payload length, payload, CRC-32 over all of the above.
  The payload begins with the packet type (FwPacketDescriptorType, 2 bytes by default).
* CCSDS TM transfer frame (Svc/Ccsds/TmFramer, downlink of ``ComCcsds``): fixed size,
  6-byte header, data field of space packets, CRC-16 trailer. No sync marker.
* CCSDS TC transfer frame (Svc/Ccsds/TcDeframer, uplink of ``ComCcsds``): 5-byte header
  holding the frame length, one space packet, CRC-16 trailer. No sync marker.

A space packet's APID is the F Prime packet type (ComCfg.Apid).
"""

from __future__ import annotations

import binascii
import struct
import zlib
from dataclasses import dataclass

START_WORD = b"\xde\xad\xbe\xef"
HEADER_SIZE = 8
TRAILER_SIZE = 4

TM_HEADER_SIZE = 6
TC_HEADER_SIZE = 5
SPACE_PACKET_HEADER_SIZE = 6
FECF_SIZE = 2
TC_MAX_FRAME_SIZE = 1024
IDLE_APID = 0x7FF
FHP_NO_PACKET_START = 0x7FF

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


def build_frame(payload: bytes) -> bytes:
    """Frame a payload per the F Prime protocol (used by tests, demo and benchmark)."""
    body = START_WORD + struct.pack(">I", len(payload)) + payload
    return body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE, the CCSDS frame error control field."""
    return binascii.crc_hqx(data, 0xFFFF)


def build_space_packet(apid: int, data: bytes) -> bytes:
    """Space packet with the given APID (used by tests)."""
    return struct.pack(">HHH", apid & 0x7FF, 0xC000, len(data) - 1) + data


def build_tm_frame(packets: bytes, frame_size: int = 1024, spacecraft_id: int = 0x44) -> bytes:
    """TM transfer frame whose data field is ``packets`` padded with an idle packet."""
    room = frame_size - TM_HEADER_SIZE - FECF_SIZE - len(packets)
    if room < 0 or 0 < room <= SPACE_PACKET_HEADER_SIZE:
        raise ValueError("packets do not fit the frame with room for an idle packet")
    if room:
        packets += build_space_packet(IDLE_APID, bytes(room - SPACE_PACKET_HEADER_SIZE))
    body = struct.pack(">HBBH", (spacecraft_id & 0x3FF) << 4, 0, 0, 0x4000) + packets
    return body + struct.pack(">H", crc16(body))


def build_tc_frame(packet: bytes, spacecraft_id: int = 0x44) -> bytes:
    """TC transfer frame carrying one space packet."""
    total = TC_HEADER_SIZE + len(packet) + FECF_SIZE
    body = struct.pack(">HHB", 0x2000 | (spacecraft_id & 0x3FF), (total - 1) & 0x3FF, 0) + packet
    return body + struct.pack(">H", crc16(body))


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
    """Incremental deframer that never withholds bytes indefinitely.

    Bytes that are not part of a valid frame are emitted as unframed units, so the
    concatenation of all emitted units always equals the input stream. A subclass
    describes its frame format through ``_next_start``, ``_frame_length`` and ``_types``.
    """

    #: Bytes skipped when a candidate frame start proves false
    _skip = 1

    def __init__(self, verify_crc: bool = True, frame_timeout_s: float = 1.0) -> None:
        self._verify_crc = verify_crc
        self._timeout = frame_timeout_s
        self._buffer = bytearray()
        self._pending_since = 0.0

    def _next_start(self, buffer: bytearray, position: int) -> int:
        """Index of the next possible frame start at or after ``position``.

        When there is none, the index from which bytes must be kept for the next call.
        """
        return position

    def _frame_length(self, buffer: bytearray, position: int) -> int | None:
        """Total length of the frame starting at ``position``.

        None when more bytes are needed to tell; 0 when this is not a frame start.
        """
        raise NotImplementedError

    def _valid(self, frame: bytes) -> bool:
        raise NotImplementedError

    def _types(self, frame: bytes) -> tuple[int, ...]:
        raise NotImplementedError

    @property
    def pending_bytes(self) -> int:
        return len(self._buffer)

    def feed(self, data: bytes, now: float) -> list[Unit]:
        was_empty = not self._buffer
        self._buffer += data
        units = self._parse()
        if units or was_empty:
            self._pending_since = now
        return units

    def touch(self, now: float) -> None:
        """Restart the stale timer, e.g. after reading was paused for back-pressure."""
        self._pending_since = now

    def flush_stale(self, now: float) -> list[Unit]:
        """Release a partial frame that has waited longer than the frame timeout."""
        if not self._buffer or now - self._pending_since < self._timeout:
            return []
        self._pending_since = now
        return self._release_head()

    def flush_all(self) -> list[Unit]:
        """Release everything buffered, e.g. because the source disconnected."""
        units: list[Unit] = []
        while self._buffer:
            units += self._release_head()
        return _merge_unframed(units)

    def _release_head(self) -> list[Unit]:
        # The buffered head never completed, so it is a false frame start: release it and
        # rescan what follows.
        cut = min(self._skip, len(self._buffer))
        stale = bytes(self._buffer[:cut])
        del self._buffer[:cut]
        return self._parse(stale)

    def _parse(self, unframed_prefix: bytes = b"") -> list[Unit]:
        units: list[Unit] = []
        unframed = bytearray(unframed_prefix)
        buffer = self._buffer
        position = 0
        while position < len(buffer):
            start = self._next_start(buffer, position)
            unframed += buffer[position:start]
            position = start
            if position >= len(buffer):
                break
            total = self._frame_length(buffer, position)
            if total is None or (total and len(buffer) - position < total):
                break
            frame = bytes(buffer[position : position + total]) if total else b""
            if not total or (self._verify_crc and not self._valid(frame)):
                skip = min(self._skip, len(buffer) - position)
                unframed += buffer[position : position + skip]
                position += skip
                continue
            if unframed:
                units.append(Unit(bytes(unframed), UNFRAMED))
                unframed.clear()
            units.append(Unit(frame, FRAME, self._types(frame)))
            position += total
        if unframed:
            units.append(Unit(bytes(unframed), UNFRAMED))
        del buffer[:position]
        return units


def _merge_unframed(units: list[Unit]) -> list[Unit]:
    merged: list[Unit] = []
    for unit in units:
        if unit.kind == UNFRAMED and merged and merged[-1].kind == UNFRAMED:
            merged[-1] = Unit(merged[-1].data + unit.data, UNFRAMED)
        else:
            merged.append(unit)
    return merged


class FprimeDeframer(Deframer):
    """F Prime protocol frames (start word, length, payload, CRC-32)."""

    _skip = len(START_WORD)

    def __init__(
        self,
        max_frame_size: int = 65536,
        descriptor_bytes: int = 2,
        verify_crc: bool = True,
        frame_timeout_s: float = 1.0,
    ) -> None:
        super().__init__(verify_crc, frame_timeout_s)
        self._max_payload = max_frame_size
        self._descriptor_bytes = descriptor_bytes

    def _next_start(self, buffer: bytearray, position: int) -> int:
        start = buffer.find(START_WORD, position)
        if start >= 0:
            return start
        # Keep a trailing partial start word; everything before it is unframed
        return max(position, len(buffer) - _partial_start_length(buffer))

    def _frame_length(self, buffer: bytearray, position: int) -> int | None:
        if len(buffer) - position < HEADER_SIZE:
            return None
        (length,) = struct.unpack_from(">I", buffer, position + len(START_WORD))
        if length > self._max_payload:
            return 0
        return HEADER_SIZE + length + TRAILER_SIZE

    def _valid(self, frame: bytes) -> bool:
        (expected,) = struct.unpack_from(">I", frame, len(frame) - TRAILER_SIZE)
        return zlib.crc32(frame[:-TRAILER_SIZE]) & 0xFFFFFFFF == expected

    def _types(self, frame: bytes) -> tuple[int, ...]:
        if len(frame) - HEADER_SIZE - TRAILER_SIZE < self._descriptor_bytes:
            return ()
        return (int.from_bytes(frame[HEADER_SIZE : HEADER_SIZE + self._descriptor_bytes], "big"),)


def _partial_start_length(buffer: bytearray) -> int:
    for keep in range(min(len(START_WORD) - 1, len(buffer)), 0, -1):
        if buffer.endswith(START_WORD[:keep]):
            return keep
    return 0


def _crc16_ok(frame: bytes) -> bool:
    return crc16(frame[:-FECF_SIZE]) == int.from_bytes(frame[-FECF_SIZE:], "big")


def _space_packet_types(data: bytes) -> tuple[int, ...]:
    """APIDs of the complete space packets in ``data``, in order."""
    types = []
    position = 0
    while len(data) - position >= SPACE_PACKET_HEADER_SIZE:
        identification, _, length = struct.unpack_from(">HHH", data, position)
        if identification >> 13:  # not packet version 0: not a space packet
            break
        types.append(identification & 0x7FF)
        position += SPACE_PACKET_HEADER_SIZE + length + 1
    return tuple(types)


class TmDeframer(Deframer):
    """Fixed-size CCSDS TM transfer frames, delimited by header checks and CRC-16."""

    def __init__(
        self,
        frame_size: int = 1024,
        spacecraft_id: int = 0x44,
        verify_crc: bool = True,
        frame_timeout_s: float = 1.0,
    ) -> None:
        super().__init__(verify_crc, frame_timeout_s)
        self._frame_size = frame_size
        # Version 0 and the spacecraft ID occupy the 12 high bits of the header
        self._prefix = (spacecraft_id & 0x3FF) << 4

    def _frame_length(self, buffer: bytearray, position: int) -> int | None:
        if len(buffer) - position < 2:
            return None
        if struct.unpack_from(">H", buffer, position)[0] & 0xFFF0 != self._prefix:
            return 0
        return self._frame_size

    def _valid(self, frame: bytes) -> bool:
        return _crc16_ok(frame)

    def _types(self, frame: bytes) -> tuple[int, ...]:
        first_header = struct.unpack_from(">H", frame, 4)[0] & 0x7FF
        if first_header == FHP_NO_PACKET_START:
            return ()
        return _space_packet_types(frame[TM_HEADER_SIZE + first_header : -FECF_SIZE])


class TcDeframer(Deframer):
    """CCSDS TC transfer frames, delimited by header checks, length field and CRC-16."""

    def __init__(
        self, spacecraft_id: int = 0x44, verify_crc: bool = True, frame_timeout_s: float = 1.0
    ) -> None:
        super().__init__(verify_crc, frame_timeout_s)
        self._spacecraft_id = spacecraft_id & 0x3FF

    def _frame_length(self, buffer: bytearray, position: int) -> int | None:
        available = len(buffer) - position
        if available < 2:
            return None
        (flags,) = struct.unpack_from(">H", buffer, position)
        # Version and reserved bits are zero
        if flags & 0xCC00 or flags & 0x3FF != self._spacecraft_id:
            return 0
        if available < TC_HEADER_SIZE:
            return None
        (length,) = struct.unpack_from(">H", buffer, position + 2)
        total = (length & 0x3FF) + 1
        return total if total > TC_HEADER_SIZE + FECF_SIZE else 0

    def _valid(self, frame: bytes) -> bool:
        return _crc16_ok(frame)

    def _types(self, frame: bytes) -> tuple[int, ...]:
        return _space_packet_types(frame[TC_HEADER_SIZE:-FECF_SIZE])[:1]
