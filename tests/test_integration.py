"""Loopback integration tests: real sockets on 127.0.0.1, ephemeral ports."""

import asyncio
import json
import time

import pytest

from fprime_link_emulator.config import (
    ControlConfig,
    DirectionSettings,
    EmulatorConfig,
    EndpointConfig,
)
from fprime_link_emulator.proxy import LinkEmulator
from frames import build_space_packet, build_tc_frame, build_tm_frame
from frames import fprime_frame as frame

HOST = "127.0.0.1"


def make_config(tmp_path, **overrides) -> EmulatorConfig:
    config = EmulatorConfig(
        flight=EndpointConfig("listen", HOST, 0),
        ground=EndpointConfig("listen", HOST, 0),
        control=ControlConfig(port=0),
        mode="raw",
        reconnect_interval_s=0.05,
        frame_timeout_s=0.2,
        log_file=str(tmp_path / "events.jsonl"),
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


class Link:
    """A running emulator with a fake FSW and a fake ground attached."""

    def __init__(self, config):
        self.config = config
        self.emulator = LinkEmulator(config)

    async def __aenter__(self):
        await self.emulator.start()
        self.fsw = await self._attach("flight")
        self.gnd = await self._attach("ground")
        await self.wait_connected()
        return self

    async def _attach(self, name):
        endpoint = self.emulator.endpoints[name]
        if endpoint.config.mode != "listen":
            return None
        return await asyncio.open_connection(HOST, endpoint.port)

    async def wait_connected(self):
        for _ in range(200):
            if all(e.writer is not None for e in self.emulator.endpoints.values()):
                return
            await asyncio.sleep(0.01)
        raise AssertionError("endpoints did not connect")

    async def __aexit__(self, *exc):
        for pair in (self.fsw, self.gnd):
            if pair is not None:
                pair[1].close()
        await self.emulator.stop()

    async def command(self, line):
        reader, writer = await asyncio.open_connection(HOST, self.emulator.control.port)
        writer.write(line.encode() + b"\n")
        reply = json.loads(await asyncio.wait_for(reader.readline(), 2))
        writer.close()
        return reply

    def events(self):
        self.emulator.log.flush()
        with open(self.config.log_file) as stream:
            return [json.loads(line) for line in stream]


async def read_exactly(reader, count, timeout=5.0):
    return await asyncio.wait_for(reader.readexactly(count), timeout)


async def read_nothing(reader, duration=0.25):
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(reader.read(1), duration)


def run(coroutine):
    asyncio.run(asyncio.wait_for(coroutine, 30))


def test_bidirectional_forwarding_is_byte_exact(tmp_path):
    async def body():
        async with Link(make_config(tmp_path)) as link:
            down, up = bytes(range(256)) * 400, b"uplink-command" * 1000
            link.fsw[1].write(down)
            link.gnd[1].write(up)
            assert await read_exactly(link.gnd[0], len(down)) == down
            assert await read_exactly(link.fsw[0], len(up)) == up
            status = await link.command("status")
            assert status["downlink"]["counters"]["forwarded_bytes"] == len(down)
            assert status["uplink"]["counters"]["forwarded_bytes"] == len(up)
            assert status["connections"]["flight"]["connected"] is True

    run(body())


def test_flight_listens_ground_connects(tmp_path):
    """FSW Drv.TcpClient topology: the emulator connects on to a listening ground."""

    async def body():
        ground = asyncio.Queue()

        async def accepted(reader, writer):
            await ground.put((reader, writer))

        server = await asyncio.start_server(accepted, HOST, 0)
        port = server.sockets[0].getsockname()[1]
        config = make_config(tmp_path, ground=EndpointConfig("connect", HOST, port))
        async with Link(config) as link:
            gnd_reader, gnd_writer = await asyncio.wait_for(ground.get(), 2)
            link.fsw[1].write(b"telemetry")
            assert await read_exactly(gnd_reader, 9) == b"telemetry"
            gnd_writer.write(b"command")
            assert await read_exactly(link.fsw[0], 7) == b"command"
            gnd_writer.close()
        server.close()

    run(body())


def test_flight_connects_and_retries_until_fsw_server_is_up(tmp_path):
    """FSW Drv.TcpServer topology: the emulator connects to FSW, which starts late."""

    async def body():
        probe = await asyncio.start_server(lambda r, w: None, HOST, 0)
        port = probe.sockets[0].getsockname()[1]
        probe.close()
        await probe.wait_closed()
        config = make_config(tmp_path, flight=EndpointConfig("connect", HOST, port))
        emulator = LinkEmulator(config)
        await emulator.start()
        gnd = await asyncio.open_connection(HOST, emulator.endpoints["ground"].port)
        gnd[1].write(b"early command")  # queued until FSW appears
        await asyncio.sleep(0.15)
        fsw = asyncio.Queue()

        async def accepted(reader, writer):
            await fsw.put((reader, writer))

        server = await asyncio.start_server(accepted, HOST, port)
        fsw_reader, fsw_writer = await asyncio.wait_for(fsw.get(), 3)
        assert await read_exactly(fsw_reader, 13) == b"early command"
        fsw_writer.write(b"tlm")
        assert await read_exactly(gnd[0], 3) == b"tlm"
        fsw_writer.close()
        gnd[1].close()
        server.close()
        await emulator.stop()

    run(body())


def test_rate_limit_end_to_end(tmp_path):
    async def body():
        config = make_config(
            tmp_path, downlink=DirectionSettings(rate_bps=160_000, burst_bytes=1000)
        )
        async with Link(config) as link:
            size = 21_000  # 1000 B burst + 20000 B at 20000 B/s = 1.0 s
            start = time.monotonic()
            link.fsw[1].write(b"d" * size)
            await read_exactly(link.gnd[0], size)
            elapsed = time.monotonic() - start
            assert 0.85 < elapsed < 1.4
            # uplink is independent and unlimited
            start = time.monotonic()
            link.gnd[1].write(b"u" * size)
            await read_exactly(link.fsw[0], size)
            assert time.monotonic() - start < 0.5

    run(body())


def test_latency_end_to_end(tmp_path):
    async def body():
        config = make_config(tmp_path, uplink=DirectionSettings(latency_s=0.3))
        async with Link(config) as link:
            start = time.monotonic()
            link.gnd[1].write(b"cmd")
            assert await read_exactly(link.fsw[0], 3) == b"cmd"
            assert 0.28 < time.monotonic() - start < 0.6

    run(body())


def test_closed_window_discards_and_keeps_connections(tmp_path):
    async def body():
        async with Link(make_config(tmp_path)) as link:
            assert (await link.command("window close"))["window"]["open"] is False
            link.fsw[1].write(b"lost-downlink")
            link.gnd[1].write(b"lost-uplink")
            await read_nothing(link.gnd[0])
            await read_nothing(link.fsw[0])
            status = await link.command("status")
            assert status["downlink"]["counters"]["window_discarded_bytes"] == 13
            assert status["uplink"]["counters"]["window_discarded_bytes"] == 11
            assert status["connections"]["flight"]["connected"] is True
            assert status["connections"]["ground"]["connected"] is True
            await link.command("window open")
            link.fsw[1].write(b"after")
            assert await read_exactly(link.gnd[0], 5) == b"after"  # same sockets, nothing stale
            names = [e["event"] for e in link.events()]
            assert "disconnect" not in names
            windows = [e["state"] for e in link.events() if e["event"] == "window"]
            assert windows == ["open", "closed", "open"]

    run(body())


def test_hold_window_applies_backpressure_then_delivers_everything(tmp_path):
    async def body():
        config = make_config(
            tmp_path,
            downlink=DirectionSettings(closed_action="hold"),
            buffer_limit_bytes=64 * 1024,
        )
        async with Link(config) as link:
            await link.command("window close")
            payload = bytes(range(256)) * 96 * 1024  # 24 MiB, far beyond the 64 KiB limit
            link.fsw[1].write(payload)
            blocked = asyncio.ensure_future(link.fsw[1].drain())
            await asyncio.sleep(0.5)
            assert not blocked.done()  # the sender is stalled by TCP back-pressure
            status = await link.command("status")
            queued = status["downlink"]["queued_bytes"]
            assert 64 * 1024 <= queued < 64 * 1024 + 65536
            assert status["downlink"]["counters"]["held_units"] > 0
            await read_nothing(link.gnd[0])
            await link.command("window open")
            assert await read_exactly(link.gnd[0], len(payload), 20) == payload
            await asyncio.wait_for(blocked, 5)

    run(body())


def test_scheduled_window_from_config(tmp_path):
    async def body():
        config = make_config(tmp_path, schedule={"windows": [{"start_s": 0.4, "duration_s": 0.4}]})
        async with Link(config) as link:
            link.fsw[1].write(b"before")
            await asyncio.sleep(0.6)
            link.fsw[1].write(b"during")
            assert await read_exactly(link.gnd[0], 6) == b"during"
            await asyncio.sleep(0.5)
            link.fsw[1].write(b"after")
            await read_nothing(link.gnd[0])
            windows = [e["state"] for e in link.events() if e["event"] == "window"]
            assert windows == ["closed", "open", "closed"]

    run(body())


def test_runtime_commands_while_data_flows(tmp_path):
    async def body():
        async with Link(make_config(tmp_path)) as link:
            link.fsw[1].write(b"one")
            assert await read_exactly(link.gnd[0], 3) == b"one"
            assert (await link.command("set downlink.drop_prob 1"))["ok"]
            link.fsw[1].write(b"two")
            await read_nothing(link.gnd[0])
            assert (await link.command("set downlink.drop_prob 0"))["ok"]
            assert (await link.command("set downlink.rate_bps 8000"))["ok"]
            assert (await link.command("get downlink.rate_bps"))["value"] == 8000
            link.fsw[1].write(b"three")
            assert await read_exactly(link.gnd[0], 5) == b"three"
            assert (await link.command("bogus"))["ok"] is False
            counters = (await link.command("status"))["downlink"]["counters"]
            assert counters["dropped_bytes"] == 3 and counters["forwarded_bytes"] == 8

    run(body())


def test_fprime_mode_targets_packet_type_and_reports_per_type(tmp_path):
    async def body():
        config = make_config(
            tmp_path,
            mode="fprime",
            downlink=DirectionSettings(drop_prob=1.0, target_types=(1,)),
        )
        async with Link(config) as link:
            events = b"".join(frame(2, bytes([i])) for i in range(20))
            stream = b"".join(frame(1, bytes([i])) + frame(2, bytes([i])) for i in range(20))
            for index in range(0, len(stream), 7):  # arbitrary TCP segmentation
                link.fsw[1].write(stream[index : index + 7])
                await link.fsw[1].drain()
            assert await read_exactly(link.gnd[0], len(events)) == events
            by_type = (await link.command("status"))["downlink"]["counters"]["by_type"]
            assert by_type["TELEM"] == {
                "rx": 20, "forwarded": 0, "dropped": 20, "window_discarded": 0, "corrupted": 0,
            }  # fmt: skip
            assert by_type["LOG"]["forwarded"] == 20

    run(body())


def test_ccsds_mode_counts_tm_down_and_passes_tc_up(tmp_path):
    async def body():
        async with Link(make_config(tmp_path, mode="ccsds", tm_frame_size=128)) as link:
            down = b"".join(
                build_tm_frame(
                    build_space_packet(1, b"t") + build_space_packet(2, b"e"), 128, count=count
                )
                for count in range(10)
            )
            up = b"sitting well" + build_tc_frame(build_space_packet(0, b"noop"))
            link.fsw[1].write(down)
            link.gnd[1].write(up)
            assert await read_exactly(link.gnd[0], len(down)) == down
            assert await read_exactly(link.fsw[0], len(up), 2) == up
            status = await link.command("status")
            by_type = status["downlink"]["counters"]["by_type"]
            assert by_type["TELEM"]["forwarded"] == by_type["LOG"]["forwarded"] == 10
            assert status["downlink"]["counters"]["forwarded_units"] == 10
            # fprime-gds has no TC deframer, so the uplink is shaped as a raw stream
            assert list(status["uplink"]["counters"]["by_type"]) == ["RAW"]

    run(body())


def test_fprime_mode_passes_non_fprime_bytes_after_timeout(tmp_path):
    async def body():
        async with Link(make_config(tmp_path, mode="fprime")) as link:
            partial = frame(1)[:9]
            link.fsw[1].write(b"plain text" + partial)
            assert await read_exactly(link.gnd[0], 10 + len(partial), 2) == b"plain text" + partial

    run(body())


def test_peer_reconnect_keeps_other_side_connected(tmp_path):
    async def body():
        async with Link(make_config(tmp_path)) as link:
            link.fsw[1].close()
            await asyncio.sleep(0.1)
            status = await link.command("status")
            assert status["connections"]["flight"]["connected"] is False
            assert status["connections"]["ground"]["connected"] is True
            link.fsw = await link._attach("flight")
            await link.wait_connected()
            link.gnd[1].write(b"hello again")
            assert await read_exactly(link.fsw[0], 11) == b"hello again"
            names = [(e["event"], e.get("endpoint")) for e in link.events()]
            assert ("disconnect", "flight") in names and ("disconnect", "ground") not in names

    run(body())


def test_connector_reconnects_after_far_end_restarts(tmp_path):
    async def body():
        ground = asyncio.Queue()

        async def accepted(reader, writer):
            await ground.put((reader, writer))

        server = await asyncio.start_server(accepted, HOST, 0)
        port = server.sockets[0].getsockname()[1]
        config = make_config(tmp_path, ground=EndpointConfig("connect", HOST, port))
        async with Link(config) as link:
            _, first = await asyncio.wait_for(ground.get(), 2)
            first.close()  # the ground restarts
            reader, second = await asyncio.wait_for(ground.get(), 3)
            await link.wait_connected()
            link.fsw[1].write(b"still here")
            assert await read_exactly(reader, 10) == b"still here"
            assert (await link.command("status"))["connections"]["flight"]["connected"]
            second.close()
        server.close()

    run(body())


def test_propagate_close(tmp_path):
    async def body():
        async with Link(make_config(tmp_path, propagate_close=True)) as link:
            link.fsw[1].close()
            assert await asyncio.wait_for(link.gnd[0].read(1), 2) == b""

    run(body())


def test_control_over_unix_socket_and_shutdown(tmp_path):
    async def body():
        path = str(tmp_path / "ctl.sock")
        config = make_config(tmp_path, control=ControlConfig(unix_socket=path))
        emulator = LinkEmulator(config)
        task = asyncio.ensure_future(emulator.run())
        for _ in range(100):
            try:
                reader, writer = await asyncio.open_unix_connection(path)
                break
            except OSError:
                await asyncio.sleep(0.01)
        writer.write(b"status\nseed 4\nshutdown\n")
        replies = [json.loads(await reader.readline()) for _ in range(3)]
        assert [r["ok"] for r in replies] == [True, True, True] and replies[1]["seed"] == 4
        await asyncio.wait_for(task, 3)

    run(body())


def test_control_rejects_oversized_and_binary_lines(tmp_path):
    async def body():
        async with Link(make_config(tmp_path)) as link:
            port = link.emulator.control.port
            reader, writer = await asyncio.open_connection(HOST, port)
            writer.write(b"\xff\xfe\n")
            assert json.loads(await reader.readline())["ok"] is False
            writer.write(b"x" * 10000 + b"\n")
            assert json.loads(await reader.readline())["ok"] is False
            writer.close()
            assert (await link.command("status"))["ok"]  # server still alive

    run(body())


def _plan_at(start_s, stop_s, loop, next_s=None):
    import datetime as dt

    now = dt.datetime.now(dt.timezone.utc)

    def at(seconds):
        return (now + dt.timedelta(seconds=seconds)).isoformat()

    end = stop_s + 60 if next_s is None else next_s - 0.1
    passes = [{"start": at(-60), "end": at(end), "radio_end": at(stop_s), "loop": loop}]
    if next_s is not None:
        passes.append({"start": at(next_s), "end": at(next_s + 60), "loop": "open"})
    return {"pass_plan": 1, "timezone": "UTC", "passes": passes}


async def _read_all(reader, timeout=0.3):
    data = b""
    try:
        while True:
            chunk = await asyncio.wait_for(reader.read(65536), timeout)
            if not chunk:
                return data, True
            data += chunk
    except asyncio.TimeoutError:
        return data, False


def test_open_loop_pass_discards_after_the_radio_stops_and_keeps_the_connection(tmp_path):
    async def scenario():
        config = make_config(tmp_path, schedule=_plan_at(-60, 0.5, "open"))
        async with Link(config) as link:
            link.fsw[1].write(b"during")
            assert (await _read_all(link.gnd[0]))[0] == b"during"
            await asyncio.sleep(0.6)
            link.fsw[1].write(b"after")
            link.gnd[1].write(b"uplink")
            await link.fsw[1].drain()
            assert await _read_all(link.gnd[0]) == (b"", False)
            assert await _read_all(link.fsw[0]) == (b"", False)  # connected, nothing arrives
            status = await link.command("status")
            assert status["window"]["flight_link"] == "up"
            assert status["connections"]["flight"]["connected"] is True

    asyncio.run(scenario())


def test_closed_loop_pass_drops_the_flight_connection_until_the_next_pass(tmp_path):
    async def scenario():
        config = make_config(tmp_path, schedule=_plan_at(-60, 0.5, "closed", next_s=1.5))
        async with Link(config) as link:
            port = link.emulator.endpoints["flight"].port
            link.fsw[1].write(b"during")
            assert (await _read_all(link.gnd[0]))[0] == b"during"
            # the radio stops: the flight side sees its connection close, the ground side does not
            assert await _read_all(link.fsw[0], 1.0) == (b"", True)
            with pytest.raises(OSError):
                await asyncio.open_connection(HOST, port)
            link.gnd[1].write(b"stale")
            await link.gnd[1].drain()
            status = await link.command("status")
            assert status["window"]["flight_link"] == "down"
            assert status["connections"]["flight"]["allowed"] is False
            assert status["connections"]["ground"]["connected"] is True
            await asyncio.sleep(1.2)
            # the next pass: the same port accepts again, and nothing sent in the gap arrives
            reader, writer = await asyncio.open_connection(HOST, port)
            link.fsw = (reader, writer)
            await link.wait_connected()
            link.gnd[1].write(b"fresh")
            assert await _read_all(reader) == (b"fresh", False)
            states = [e["state"] for e in link.events() if e["event"] == "flight_link"]
            assert states == ["down", "up"]

    asyncio.run(scenario())


def test_a_window_override_does_not_take_the_flight_link_down(tmp_path):
    async def scenario():
        config = make_config(tmp_path, schedule=_plan_at(-60, 0.3, "closed"))
        async with Link(config) as link:
            assert await _read_all(link.fsw[0], 1.0) == (b"", True)
            await link.command("window open")
            port = link.emulator.endpoints["flight"].port
            for _ in range(100):
                if link.emulator.endpoints["flight"].status()["allowed"]:
                    break
                await asyncio.sleep(0.01)
            link.fsw = await asyncio.open_connection(HOST, port)
            await link.wait_connected()
            link.fsw[1].write(b"again")
            assert (await _read_all(link.gnd[0]))[0] == b"again"

    asyncio.run(scenario())


def test_closed_loop_drop_is_not_propagated_to_the_ground(tmp_path):
    async def scenario():
        plan = _plan_at(-60, 0.3, "closed")
        async with Link(make_config(tmp_path, schedule=plan, propagate_close=True)) as link:
            assert await _read_all(link.fsw[0], 1.0) == (b"", True)
            assert await _read_all(link.gnd[0]) == (b"", False)
            status = await link.command("status")
            assert status["connections"]["ground"]["connected"] is True

    asyncio.run(scenario())


def test_closed_loop_pass_with_a_connecting_flight_endpoint_stays_away_until_the_next_pass(
    tmp_path,
):
    async def scenario():
        accepted = []

        async def accept(reader, writer):
            accepted.append((reader, writer))

        server = await asyncio.start_server(accept, HOST, 0)
        port = server.sockets[0].getsockname()[1]
        config = make_config(
            tmp_path,
            flight=EndpointConfig("connect", HOST, port),
            schedule=_plan_at(-60, 0.3, "closed", next_s=1.2),
        )
        try:
            async with Link(config) as link:
                assert len(accepted) == 1
                assert await _read_all(accepted[0][0], 1.0) == (b"", True)
                await asyncio.sleep(0.4)  # several reconnect intervals into the gap
                flight = link.emulator.endpoints["flight"].status()
                assert (flight["allowed"], flight["connected"]) == (False, False)
                assert len(accepted) == 1
                await asyncio.sleep(0.8)
                await link.wait_connected()
                assert len(accepted) == 2
        finally:
            server.close()

    asyncio.run(scenario())


def test_a_flight_port_taken_in_the_gap_is_listened_on_again_once_free(tmp_path, monkeypatch):
    monkeypatch.setattr("fprime_link_emulator.proxy.LISTEN_RETRY_S", 0.05)

    async def scenario():
        config = make_config(tmp_path, schedule=_plan_at(-60, 0.3, "closed", next_s=1.0))
        async with Link(config) as link:
            port = link.emulator.endpoints["flight"].port
            assert await _read_all(link.fsw[0], 1.0) == (b"", True)
            squatter = await asyncio.start_server(lambda r, w: w.close(), HOST, port)
            await asyncio.sleep(1.0)  # the next pass has started and the port is taken
            status = await link.command("status")
            assert status["connections"]["flight"]["allowed"] is False
            squatter.close()
            await squatter.wait_closed()
            for _ in range(100):
                if link.emulator.endpoints["flight"].status()["allowed"]:
                    break
                await asyncio.sleep(0.02)
            link.fsw = await asyncio.open_connection(HOST, port)
            await link.wait_connected()
            events = [e for e in link.events() if e["event"] == "flight_link"]
            assert [e["state"] for e in events][0] == "down"
            assert any("error" in e for e in events)
            assert events[-1] == {**events[-1], "state": "up"}

    asyncio.run(scenario())
