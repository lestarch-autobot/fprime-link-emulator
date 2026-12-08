import struct

import pytest

from fprime_link_emulator import gds
from fprime_link_emulator.errors import ConfigError
from fprime_link_emulator.framing import (
    FRAME,
    RAW,
    UNFRAMED,
    FprimeDeframer,
    RawUnitizer,
    TmDeframer,
)
from frames import (
    FHP_NO_PACKET_START,
    build_frame,
    build_space_packet,
    build_tm_frame,
)
from frames import fprime_frame as frame

START_WORD = b"\xde\xad\xbe\xef"


def test_raw_unitizer_one_unit_per_chunk():
    units = RawUnitizer().feed(b"hello", 0.0)
    assert [(u.data, u.kind, u.types) for u in units] == [(b"hello", RAW, ())]


def test_single_frame_with_type():
    units = FprimeDeframer().feed(frame(1), 0.0)
    assert [(u.kind, u.types) for u in units] == [(FRAME, (1,))]
    assert units[0].data == frame(1)


def test_coalesced_frames():
    units = FprimeDeframer().feed(frame(1) + frame(2) + frame(3), 0.0)
    assert [u.types for u in units] == [(1,), (2,), (3,)]


def test_split_frame_byte_by_byte():
    deframer = FprimeDeframer()
    data = frame(2, b"x" * 50)
    units = []
    for index in range(len(data)):
        units += deframer.feed(data[index : index + 1], 0.0)
    assert [u.data for u in units] == [data]
    assert deframer.pending_bytes == 0


def test_unframed_between_frames_preserves_bytes():
    stream = b"junk" + frame(1) + b"more" + frame(2) + b"tail"
    deframer = FprimeDeframer()
    units = deframer.feed(stream, 0.0)
    # fprime-gds keeps the short tail until it could tell whether a frame starts there
    assert [u.kind for u in units] == [UNFRAMED, FRAME, UNFRAMED, FRAME]
    units += deframer.flush_all()
    assert [u.kind for u in units] == [UNFRAMED, FRAME, UNFRAMED, FRAME, UNFRAMED]
    assert b"".join(u.data for u in units) == stream


def test_bad_crc_is_unframed_and_stream_is_preserved():
    bad = bytearray(frame(1))
    bad[-1] ^= 0xFF
    stream = bytes(bad) + frame(2)
    units = FprimeDeframer().feed(stream, 0.0)
    assert [u.kind for u in units] == [UNFRAMED, FRAME]
    assert b"".join(u.data for u in units) == stream


def test_length_beyond_the_fprime_gds_limit_is_unframed():
    stream = START_WORD + struct.pack(">I", 4096) + b"zz" + frame(1)
    units = FprimeDeframer().feed(stream, 0.0)
    assert [u.kind for u in units] == [UNFRAMED, FRAME]
    assert b"".join(u.data for u in units) == stream


def test_garbage_before_a_split_frame():
    deframer = FprimeDeframer()
    data = frame(1)
    units = deframer.feed(b"ab" + data[:2], 0.0)
    units += deframer.feed(data[2:], 0.0)
    assert [(u.kind, u.data) for u in units] == [(UNFRAMED, b"ab"), (FRAME, data)]


def test_stale_partial_frame_is_flushed_after_timeout():
    deframer = FprimeDeframer(frame_timeout_s=1.0)
    partial = frame(1)[:10]
    assert deframer.feed(partial, 0.0) == []
    assert deframer.flush_stale(0.5) == []
    units = deframer.flush_stale(1.0)
    assert [(u.kind, u.data) for u in units] == [(UNFRAMED, partial)]
    assert deframer.pending_bytes == 0


def test_frames_continue_after_a_stale_flush():
    deframer = FprimeDeframer(frame_timeout_s=1.0)
    deframer.feed(START_WORD + struct.pack(">I", 3000), 0.0)
    deframer.flush_stale(2.0)
    assert [u.kind for u in deframer.feed(frame(1), 2.0)] == [FRAME]


def test_touch_restarts_stale_timer():
    deframer = FprimeDeframer(frame_timeout_s=1.0)
    deframer.feed(frame(1)[:10], 0.0)
    deframer.touch(5.0)
    assert deframer.flush_stale(5.5) == []


def test_short_payload_has_no_type():
    units = FprimeDeframer().feed(build_frame(b"\x01"), 0.0)
    assert [(u.kind, u.types) for u in units] == [(FRAME, ())]


def test_large_garbage_is_preserved():
    stream = bytes(range(256)) * 64
    deframer = FprimeDeframer()
    units = deframer.feed(stream, 0.0) + deframer.flush_all()
    assert {u.kind for u in units} == {UNFRAMED}
    assert b"".join(u.data for u in units) == stream


# ---- CCSDS ------------------------------------------------------------------------


def tm(*apids: int, size: int = 128, **header) -> bytes:
    packets = b"".join(build_space_packet(apid, b"data") for apid in apids)
    return build_tm_frame(packets, frame_size=size, **header)


def test_tm_frames_report_every_packet_type():
    deframer = TmDeframer(frame_size=128)
    units = deframer.feed(tm(1, 2, 1) + tm(2, count=1), 0.0)
    assert [u.kind for u in units] == [FRAME, FRAME]
    # fprime-gds drops idle packets
    assert [u.types for u in units] == [(1, 2, 1), (2,)]
    assert all(len(u.data) == 128 for u in units)


def test_tm_frames_split_arbitrarily():
    deframer = TmDeframer(frame_size=128)
    stream = tm(1) + tm(2, count=1) + tm(3, count=2)
    units = []
    for index in range(0, len(stream), 37):
        units += deframer.feed(stream[index : index + 37], 0.0)
    assert [u.types for u in units] == [(1,), (2,), (3,)]
    assert b"".join(u.data for u in units) == stream


def test_tm_resynchronises_after_garbage_and_bad_crc():
    deframer = TmDeframer(frame_size=128)
    bad = bytearray(tm(1))
    bad[50] ^= 1
    stream = b"\x01\x02\x03" + tm(1) + bytes(bad) + tm(2)
    units = deframer.feed(stream, 0.0)
    assert [u.kind for u in units] == [UNFRAMED, FRAME, UNFRAMED, FRAME]
    assert b"".join(u.data for u in units) == stream
    assert len(units[2].data) == 128


@pytest.mark.parametrize("ids", [{"spacecraft_id": 0x55}, {"virtual_channel_id": 2}])
def test_tm_other_spacecraft_or_channel_is_unframed(ids):
    deframer = TmDeframer(frame_size=128, **ids)
    units = deframer.feed(tm(1), 0.0) + deframer.flush_all()
    assert {u.kind for u in units} == {UNFRAMED}
    assert b"".join(u.data for u in units) == tm(1)


def test_tm_frame_without_packet_start_has_no_types():
    units = TmDeframer(frame_size=128).feed(tm(1, first_header=FHP_NO_PACKET_START), 0.0)
    assert [(u.kind, u.types) for u in units] == [(FRAME, ())]


def test_tm_packet_spanning_frames_counts_with_the_frame_completing_it():
    packet = build_space_packet(3, bytes(150))
    first = build_tm_frame(packet[:120], frame_size=128)
    rest = packet[120:]
    second = build_tm_frame(
        rest + build_space_packet(1, b"data"), frame_size=128, count=1, first_header=len(rest)
    )
    units = TmDeframer(frame_size=128).feed(first + second, 0.0)
    assert [(u.kind, u.types) for u in units] == [(FRAME, ()), (FRAME, (3, 1))]


def test_tm_partial_frame_flushes_when_stale_or_closed():
    deframer = TmDeframer(frame_size=128, frame_timeout_s=1.0)
    partial = tm(1)[:100]
    assert deframer.feed(partial, 0.0) == []
    assert deframer.pending_bytes == 100
    assert deframer.flush_stale(0.5) == []
    units = deframer.flush_stale(1.5)
    assert [(u.kind, u.data) for u in units] == [(UNFRAMED, partial)]
    assert deframer.pending_bytes == 0


# ---- fprime-gds seam --------------------------------------------------------------


def test_packet_type_names_come_from_fprime_gds():
    names = gds.packet_types()
    assert (names["COMMAND"], names["TELEM"], names["LOG"]) == (0, 1, 2)
    assert gds.packet_type_name(1) == "TELEM"
    assert gds.packet_type_name(0x321) == "0x321"


def test_missing_fprime_gds_is_a_configuration_error(monkeypatch):
    import importlib

    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", missing)
    with pytest.raises(ConfigError, match="fprime-gds"):
        FprimeDeframer()
    assert gds.packet_type_name(1) == "0x1"
