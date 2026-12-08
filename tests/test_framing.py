import struct

from fprime_link_emulator.framing import (
    FRAME,
    RAW,
    START_WORD,
    UNFRAMED,
    FprimeDeframer,
    RawUnitizer,
    TcDeframer,
    TmDeframer,
    build_frame,
    build_space_packet,
    build_tc_frame,
    build_tm_frame,
    crc16,
)


def frame(ptype: int, body: bytes = b"abc") -> bytes:
    return build_frame(struct.pack(">H", ptype) + body)


def test_build_frame_layout():
    data = build_frame(b"\x00\x01xy")
    assert data[:4] == START_WORD
    assert struct.unpack(">I", data[4:8])[0] == 4
    assert len(data) == 8 + 4 + 4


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
    units = FprimeDeframer().feed(stream, 0.0)
    assert [u.kind for u in units] == [UNFRAMED, FRAME, UNFRAMED, FRAME, UNFRAMED]
    assert b"".join(u.data for u in units) == stream


def test_bad_crc_is_unframed_and_stream_is_preserved():
    bad = bytearray(frame(1))
    bad[-1] ^= 0xFF
    stream = bytes(bad) + frame(2)
    units = FprimeDeframer().feed(stream, 0.0)
    assert [u.kind for u in units] == [UNFRAMED, FRAME]
    assert b"".join(u.data for u in units) == stream


def test_bad_crc_accepted_when_verification_off():
    bad = bytearray(frame(1))
    bad[-1] ^= 0xFF
    units = FprimeDeframer(verify_crc=False).feed(bytes(bad), 0.0)
    assert [u.kind for u in units] == [FRAME]


def test_oversized_length_is_unframed():
    stream = START_WORD + struct.pack(">I", 1000) + b"zz" + frame(1)
    units = FprimeDeframer(max_frame_size=100).feed(stream, 0.0)
    assert [u.kind for u in units] == [UNFRAMED, FRAME]
    assert b"".join(u.data for u in units) == stream


def test_partial_start_word_is_kept_then_completed():
    deframer = FprimeDeframer()
    data = frame(1)
    assert [u.data for u in deframer.feed(b"ab" + data[:2], 0.0)] == [b"ab"]
    assert [u.kind for u in deframer.feed(data[2:], 0.0)] == [FRAME]


def test_stale_partial_frame_is_flushed_after_timeout():
    deframer = FprimeDeframer(frame_timeout_s=1.0)
    partial = frame(1)[:10]
    assert deframer.feed(partial, 0.0) == []
    assert deframer.flush_stale(0.5) == []
    units = deframer.flush_stale(1.0)
    assert b"".join(u.data for u in units) == partial
    assert all(u.kind == UNFRAMED for u in units)
    assert deframer.pending_bytes == 0


def test_stale_flush_recovers_frame_hidden_behind_false_start():
    deframer = FprimeDeframer(frame_timeout_s=1.0, max_frame_size=1 << 20)
    good = frame(1)
    stream = START_WORD + struct.pack(">I", 5000) + good
    assert deframer.feed(stream, 0.0) == []
    units = deframer.flush_stale(2.0)
    assert [u.kind for u in units] == [UNFRAMED, FRAME]
    assert b"".join(u.data for u in units) == stream


def test_touch_restarts_stale_timer():
    deframer = FprimeDeframer(frame_timeout_s=1.0)
    deframer.feed(frame(1)[:10], 0.0)
    deframer.touch(5.0)
    assert deframer.flush_stale(5.5) == []


def test_short_payload_has_no_type():
    units = FprimeDeframer().feed(build_frame(b"\x01"), 0.0)
    assert [(u.kind, u.types) for u in units] == [(FRAME, ())]


# ---- CCSDS ------------------------------------------------------------------------


def tm(*apids: int, size: int = 128) -> bytes:
    return build_tm_frame(
        b"".join(build_space_packet(apid, b"data") for apid in apids), frame_size=size
    )


def tc(apid: int = 0, data: bytes = b"\x00\x00\x00\x01") -> bytes:
    return build_tc_frame(build_space_packet(apid, data))


def test_crc16_is_ccitt_false():
    assert crc16(b"123456789") == 0x29B1


def test_tm_frames_report_every_packet_type():
    deframer = TmDeframer(frame_size=128)
    units = deframer.feed(tm(1, 2, 1) + tm(2), 0.0)
    assert [u.kind for u in units] == [FRAME, FRAME]
    assert units[0].types == (1, 2, 1, 0x7FF)
    assert units[1].types == (2, 0x7FF)
    assert all(len(u.data) == 128 for u in units)


def test_tm_frames_split_arbitrarily():
    deframer = TmDeframer(frame_size=128)
    stream = tm(1) + tm(2) + tm(3)
    units = []
    for index in range(0, len(stream), 37):
        units += deframer.feed(stream[index : index + 37], 0.0)
    assert [u.types[0] for u in units] == [1, 2, 3]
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


def test_tm_other_spacecraft_is_unframed():
    deframer = TmDeframer(frame_size=128, spacecraft_id=0x55)
    assert [u.kind for u in deframer.feed(tm(1), 0.0)] == [UNFRAMED]


def test_tm_frame_without_packet_start_has_no_types():
    frame_bytes = bytearray(tm(1))
    frame_bytes[4:6] = struct.pack(">H", 0x4000 | 0x7FF)
    frame_bytes[-2:] = struct.pack(">H", crc16(bytes(frame_bytes[:-2])))
    units = TmDeframer(frame_size=128).feed(bytes(frame_bytes), 0.0)
    assert [(u.kind, u.types) for u in units] == [(FRAME, ())]


def test_tm_partial_frame_flushes_when_stale_or_closed():
    deframer = TmDeframer(frame_size=128, frame_timeout_s=1.0)
    partial = tm(1)[:100]
    assert deframer.feed(partial, 0.0) == []
    assert deframer.pending_bytes == 100
    units = deframer.flush_all()
    assert [(u.kind, u.data) for u in units] == [(UNFRAMED, partial)]
    assert deframer.pending_bytes == 0


def test_tc_frames_and_keepalive_text():
    stream = b"sitting well" + tc(0) + tc(3, b"file-uplink-data") + b"sitting well"
    deframer = TcDeframer(frame_timeout_s=1.0)
    units = deframer.feed(stream, 0.0)
    units += deframer.flush_all()
    # The last byte waits for a second one before it can be ruled out as a frame start
    assert [u.types for u in units if u.kind == FRAME] == [(0,), (3,)]
    assert [u.data for u in units if u.kind == UNFRAMED] == [b"sitting well", b"sitting wel", b"l"]
    assert b"".join(u.data for u in units) == stream


def test_tc_bad_crc_is_unframed():
    bad = bytearray(tc())
    bad[-1] ^= 0xFF
    deframer = TcDeframer()
    units = deframer.feed(bytes(bad) + tc(), 0.0)
    assert [u.kind for u in units] == [UNFRAMED, FRAME]
    assert b"".join(u.data for u in units) == bytes(bad) + tc()


def test_tc_split_byte_by_byte():
    deframer = TcDeframer()
    units = []
    for byte in tc() + tc(3):
        units += deframer.feed(bytes([byte]), 0.0)
    assert [u.types for u in units] == [(0,), (3,)]


def test_flush_all_recovers_frames_behind_a_false_start():
    deframer = FprimeDeframer(max_frame_size=1 << 20)
    stream = START_WORD + struct.pack(">I", 5000) + frame(1) + frame(2)[:9]
    assert deframer.feed(stream, 0.0) == []
    units = deframer.flush_all()
    assert [u.kind for u in units] == [UNFRAMED, FRAME, UNFRAMED]
    assert b"".join(u.data for u in units) == stream
