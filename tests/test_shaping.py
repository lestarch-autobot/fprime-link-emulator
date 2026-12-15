import io
import json
import random

import pytest

from fprime_link_emulator.config import DirectionSettings
from fprime_link_emulator.eventlog import EventLog
from fprime_link_emulator.framing import FprimeDeframer, RawUnitizer, TmDeframer
from fprime_link_emulator.shaping import DirectionShaper, TokenBucket, flip_bits
from frames import build_space_packet, build_tm_frame
from frames import fprime_frame as frame


def shaper(mode="raw", seed=0, limit=1 << 20, log=None, **settings):
    unitizer = RawUnitizer() if mode == "raw" else FprimeDeframer()
    return DirectionShaper(
        "downlink", DirectionSettings(**settings), unitizer, seed, limit, log=log
    )


def drain(s, now, window_open=True):
    return b"".join(s.poll(now, window_open)[0])


# ---- token bucket -----------------------------------------------------------------


def test_bucket_unlimited_when_rate_zero():
    bucket = TokenBucket(0, 100)
    assert bucket.delay_until_ready(10**9, 0.0) == 0.0


def test_bucket_burst_then_steady_rate():
    bucket = TokenBucket(8000, 1000)  # 1000 B/s
    assert bucket.delay_until_ready(1000, 0.0) == 0.0
    bucket.consume(1000, 0.0)
    assert bucket.delay_until_ready(500, 0.0) == pytest.approx(0.5)
    assert bucket.delay_until_ready(500, 0.5) == 0.0


def test_bucket_does_not_accumulate_beyond_burst():
    bucket = TokenBucket(8000, 1000)
    bucket.consume(1000, 0.0)
    bucket.consume(1000, 100.0)
    assert bucket.delay_until_ready(1, 100.0) > 0


def test_bucket_unit_larger_than_burst_goes_into_debt():
    bucket = TokenBucket(8000, 100)
    assert bucket.delay_until_ready(1000, 0.0) == 0.0
    bucket.consume(1000, 0.0)
    # 900 B of debt + 1 B needed at 1000 B/s
    assert bucket.delay_until_ready(1, 0.0) == pytest.approx(0.901)


def test_bucket_reconfigure_takes_effect():
    bucket = TokenBucket(8000, 1000)
    bucket.consume(1000, 0.0)
    bucket.configure(80000, 1000, 0.0)
    assert bucket.delay_until_ready(1000, 0.0) == pytest.approx(0.1)


def test_long_run_rate_is_enforced():
    s = shaper(rate_bps=8000, burst_bytes=100)
    for _ in range(100):
        s.ingest(b"x" * 100, 0.0)
    now, sent = 0.0, 0
    while now <= 5.0:
        chunks, wake = s.poll(now, True)
        sent += sum(map(len, chunks))
        now = wake if wake is not None else now + 1
    assert 5000 <= sent <= 5200


def test_runtime_rate_change_applies_to_queued_data():
    s = shaper(rate_bps=8, burst_bytes=1)
    s.ingest(b"x" * 100, 0.0)
    s.ingest(b"y" * 100, 0.0)
    assert len(drain(s, 0.0)) == 100
    assert drain(s, 1.0) == b""
    s.settings.rate_bps = 0
    assert len(drain(s, 1.0)) == 100


# ---- faults -----------------------------------------------------------------------


def test_flip_bits():
    assert flip_bits(b"\x00\x00", [0, 15]) == b"\x80\x01"


def test_passthrough_is_byte_exact():
    s = shaper()
    s.ingest(b"abc", 0.0)
    s.ingest(b"def", 0.0)
    assert drain(s, 0.0) == b"abcdef"
    assert s.stats.counters["forwarded_bytes"] == 6
    assert s.stats.counters["rx_units"] == 2


def test_drop_all_and_none():
    s = shaper(drop_prob=1.0)
    s.ingest(b"abc", 0.0)
    assert drain(s, 0.0) == b""
    assert s.stats.counters["dropped_bytes"] == 3


def test_drop_probability_is_seeded_and_reproducible():
    def run(seed):
        s = shaper(seed=seed, drop_prob=0.5)
        for index in range(200):
            s.ingest(bytes([index]), 0.0)
        return drain(s, 0.0)

    assert run(7) == run(7)
    assert run(7) != run(8)
    assert 60 < len(run(7)) < 140


def burst_run(seed, burst, units=2000):
    """Counters of a run, and the drop reasons in order (None for a forwarded unit)."""
    stream = io.StringIO()
    s = shaper(seed=seed, log=EventLog(stream), drop_prob=0.05, drop_burst_max=burst)
    for index in range(units):
        s.ingest(bytes([index % 256]), float(index))
        s.poll(float(index), True)
    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    return s.stats.counters, [r.get("reason") for r in records if r["event"] in ("drop", "forward")]


def test_drop_burst_loses_consecutive_units_up_to_the_maximum():
    counters, reasons = burst_run(5, 8)
    # Length of each burst: its "random" drop and the "burst" drops that follow it
    lengths, current = [], 0
    for reason in reasons:
        if reason == "burst":
            current += 1
            continue
        if current:
            lengths.append(current)
        current = 1 if reason == "random" else 0
    if current:
        lengths.append(current)
    assert len(lengths) > 20
    assert min(lengths) >= 1 and max(lengths) <= 8
    assert len(set(lengths)) > 3  # lengths vary
    assert counters["dropped_units"] == sum(lengths)


def test_drop_burst_is_seeded_and_reproducible():
    assert burst_run(5, 8) == burst_run(5, 8)
    assert burst_run(5, 8)[1] != burst_run(6, 8)[1]


def test_drop_burst_of_one_keeps_the_drop_decisions():
    def run(**settings):
        s = shaper(seed=7, drop_prob=0.5, **settings)
        for index in range(200):
            s.ingest(bytes([index]), 0.0)
        return drain(s, 0.0)

    # The decisions of the version without bursts: one draw of the drop generator for each unit
    reference = random.Random("7/downlink/drop")
    expected = bytes(index for index in range(200) if reference.random() >= 0.5)
    assert run() == run(drop_burst_max=1) == expected
    assert len(run(drop_burst_max=6)) < len(expected)


def burst_started(**settings):
    """Shaper of seed 0 whose first unit was dropped and started a burst with 7 units left."""
    s = shaper(seed=0, drop_prob=1.0, drop_burst_max=50, **settings)
    s.ingest(b"a", 0.0)
    return s


def feed(s, data):
    """One unit for each byte."""
    for value in data:
        s.ingest(bytes([value]), 0.0)


def test_drop_burst_continues_at_any_drop_probability():
    s = burst_started()
    s.settings.drop_prob = 1e-9
    feed(s, b"bcdefgh")
    assert drain(s, 0.0) == b""
    feed(s, b"i")
    assert drain(s, 0.0) == b"i"


def test_drop_burst_ends_when_drops_are_disabled():
    s = burst_started()
    s.settings.drop_prob = 0.0
    s.ingest(b"b", 0.0)
    s.settings.drop_prob = 1e-9
    s.ingest(b"c", 0.0)
    assert drain(s, 0.0) == b"bc"


def test_drop_burst_ends_on_reseed():
    s = burst_started()
    s.reseed(0)
    s.settings.drop_prob = 1e-9
    s.ingest(b"b", 0.0)
    assert drain(s, 0.0) == b"b"


def test_lower_drop_burst_maximum_shortens_a_burst():
    s = burst_started()
    s.settings.drop_prob = 1e-9
    s.settings.drop_burst_max = 3
    feed(s, b"bcde")
    assert drain(s, 0.0) == b"de"


def test_drop_burst_skips_untargeted_frames():
    stream = io.StringIO()
    # Seed 4 draws a burst of 3: the frames of type 2 neither end it nor count in it
    s = shaper(
        mode="fprime",
        seed=4,
        log=EventLog(stream),
        drop_prob=1.0,
        drop_burst_max=3,
        target_types=(1,),
    )
    s.ingest(frame(1), 0.0)
    s.settings.drop_prob = 1e-9
    s.ingest(frame(2) + frame(2) + frame(1) + frame(1) + frame(1), 0.0)
    assert drain(s, 0.0) == frame(2) + frame(2) + frame(1)
    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [r["reason"] for r in records if r["event"] == "drop"] == ["random", "burst", "burst"]


def test_reseed_restarts_sequence():
    s = shaper(seed=3, drop_prob=0.5)
    for index in range(50):
        s.ingest(bytes([index]), 0.0)
    first = drain(s, 0.0)
    s.reseed(3)
    for index in range(50):
        s.ingest(bytes([index]), 0.0)
    assert drain(s, 0.0) == first


def test_corruption_flips_exact_bit_count_and_keeps_length():
    s = shaper(corrupt_prob=1.0, corrupt_bits=3)
    data = bytes(64)
    s.ingest(data, 0.0)
    out = drain(s, 0.0)
    assert len(out) == len(data)
    assert sum(bin(b).count("1") for b in out) == 3
    assert s.stats.counters["corrupted_units"] == 1
    assert s.stats.counters["corrupted_bits"] == 3


def test_ber_rate_is_statistically_right():
    s = shaper(ber=0.01)
    total = 0
    for _ in range(100):
        s.ingest(bytes(1000), 0.0)
        total += sum(bin(b).count("1") for b in drain(s, 0.0))
    assert 7000 < total < 9000  # 800000 bits * 0.01


def test_ber_one_flips_every_bit():
    s = shaper(ber=1.0)
    s.ingest(bytes(4), 0.0)
    assert drain(s, 0.0) == b"\xff" * 4


def test_target_types_limits_faults_to_named_frames():
    s = shaper(mode="fprime", drop_prob=1.0, target_types=(1,))
    stream = frame(1) + frame(2) + b"junk" + frame(1) + frame(3)
    s.ingest(stream, 0.0)
    s.tick(10.0)
    assert drain(s, 10.0) == frame(2) + b"junk" + frame(3)
    by_type = s.stats.as_dict()["by_type"]
    assert by_type["TELEM"]["dropped"] == 2
    assert by_type["LOG"]["forwarded"] == 1
    assert by_type["UNFRAMED"]["forwarded"] == 1


# ---- latency ----------------------------------------------------------------------


def test_latency_delays_release():
    s = shaper(latency_s=2.0)
    s.ingest(b"abc", 1.0)
    chunks, wake = s.poll(1.0, True)
    assert chunks == [] and wake == pytest.approx(3.0)
    assert drain(s, 3.0) == b"abc"


def test_jitter_never_reorders():
    s = shaper(seed=5, latency_s=1.0, jitter_s=1.0)
    for index in range(200):
        s.ingest(bytes([index]), index * 0.01)
    out, now = b"", 0.0
    while s.queued_units:
        chunks, wake = s.poll(now, True)
        out += b"".join(chunks)
        now = wake if wake is not None else now
    assert out == bytes(range(200))


# ---- window -----------------------------------------------------------------------


def test_closed_window_discard():
    s = shaper(closed_action="discard")
    s.ingest(b"abc", 0.0)
    assert drain(s, 0.0, window_open=False) == b""
    assert s.queued_bytes == 0
    assert s.stats.counters["window_discarded_bytes"] == 3
    assert drain(s, 1.0) == b""


def test_closed_window_hold_then_release_in_order():
    s = shaper(closed_action="hold")
    s.ingest(b"abc", 0.0)
    s.ingest(b"def", 0.0)
    assert drain(s, 0.0, window_open=False) == b""
    assert drain(s, 0.5, window_open=False) == b""
    assert s.queued_bytes == 6
    assert s.stats.counters["held_units"] == 2  # counted once each
    assert drain(s, 1.0) == b"abcdef"


def test_hold_fills_buffer_and_signals_backpressure():
    s = shaper(closed_action="hold", limit=10)
    s.ingest(b"x" * 6, 0.0)
    assert not s.full
    s.ingest(b"x" * 6, 0.0)
    s.poll(0.0, False)
    assert s.full
    drain(s, 1.0)
    assert not s.full


def test_latency_applies_before_window_decision():
    s = shaper(latency_s=1.0, closed_action="discard")
    s.ingest(b"abc", 0.0)
    assert s.poll(0.0, False) == ([], pytest.approx(1.0))
    assert drain(s, 1.0, window_open=True) == b"abc"


# ---- logging ----------------------------------------------------------------------


def test_events_are_logged_with_timestamps():
    stream = io.StringIO()
    s = shaper(log=EventLog(stream), drop_prob=0.0, closed_action="hold")
    s.ingest(b"abc", 0.0)
    s.poll(0.0, False)
    s.poll(0.0, True)
    s.settings.closed_action = "discard"
    s.ingest(b"abc", 0.0)
    s.poll(0.0, False)
    s.settings.corrupt_prob = 1.0
    s.ingest(b"abc", 0.0)
    s.settings.drop_prob = 1.0
    s.ingest(b"abc", 0.0)
    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [r["event"] for r in records] == ["hold", "forward", "drop", "corrupt", "drop"]
    assert [r.get("reason") for r in records if r["event"] == "drop"] == ["window", "random"]
    for record in records:
        assert record["dir"] == "downlink" and record["bytes"] == 3
        assert "time" in record and "t" in record


# ---- unit size --------------------------------------------------------------------


def test_bytes_outside_frames_are_cut_into_bounded_units():
    s = shaper()
    s.ingest(bytes(range(250)) * 10, 0.0)  # 2500 bytes, default unit 1024
    assert s.stats.counters["rx_units"] == 3
    assert drain(s, 0.0) == bytes(range(250)) * 10


def test_frames_are_never_cut():
    s = shaper(mode="fprime")
    big = frame(1, bytes(4000))
    s.ingest(big, 0.0)
    assert s.stats.counters["rx_units"] == 1
    assert drain(s, 0.0) == big


def test_large_read_is_rate_limited_not_sent_whole():
    s = shaper(rate_bps=8000, burst_bytes=1024)
    s.ingest(bytes(10240), 0.0)
    assert len(drain(s, 0.0)) == 1024
    assert drain(s, 1.0) == b""
    assert len(drain(s, 1.1)) == 1024


# ---- CCSDS frames carrying several packets ----------------------------------------


def test_frame_with_several_packets_is_targeted_and_counted_per_packet():
    settings = DirectionSettings(drop_prob=1.0, target_types=(1,))
    s = DirectionShaper("downlink", settings, TmDeframer(frame_size=128))
    mixed = build_tm_frame(build_space_packet(1, b"tlm") + build_space_packet(2, b"evt"), 128)
    events = build_tm_frame(build_space_packet(2, b"evt"), 128)
    s.ingest(mixed + events, 0.0)
    assert drain(s, 0.0) == events  # the mixed frame carries telemetry, so it is dropped
    by_type = s.stats.as_dict()["by_type"]
    assert by_type["TELEM"]["dropped"] == 1
    assert (by_type["LOG"]["dropped"], by_type["LOG"]["forwarded"]) == (1, 1)
    assert s.stats.counters["dropped_units"] == 1


def test_source_close_releases_partial_frame():
    s = shaper(mode="fprime")
    s.ingest(frame(1)[:10], 0.0)
    assert drain(s, 0.0) == b""
    s.source_closed(0.0)
    assert drain(s, 0.0) == frame(1)[:10]
