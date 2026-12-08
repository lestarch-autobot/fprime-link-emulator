#!/usr/bin/env python3
"""Local loopback demonstration of fprime-link-emulator.

Starts a fake ground (TCP server), the link emulator and a fake flight computer (TCP
client, like Drv.TcpClient), then walks through rate limiting, targeted drops, corruption,
com windows (discard and hold) and a schedule, all driven over the control channel.

    python examples/loopback_demo.py
"""

from __future__ import annotations

import asyncio
import json
import struct
import tempfile
import time
from pathlib import Path

from fprime_gds.common.communication.framing import FpFramerDeframer

from fprime_link_emulator.config import ControlConfig, EmulatorConfig, EndpointConfig
from fprime_link_emulator.framing import FprimeDeframer
from fprime_link_emulator.proxy import LinkEmulator

HOST = "127.0.0.1"
TELEM, LOG = 1, 2


def frame(ptype: int, size: int = 100) -> bytes:
    return FpFramerDeframer().frame(struct.pack(">H", ptype) + bytes(size - 2))


class Ground:
    """Fake ground system: counts the frames it receives by packet type."""

    def __init__(self) -> None:
        self.frames: dict[str, int] = {"TELEM": 0, "LOG": 0, "bad": 0}
        self.bytes = 0
        self._deframer = FprimeDeframer()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(65536):
            self.bytes += len(data)
            for unit in self._deframer.feed(data, time.monotonic()):
                name = {TELEM: "TELEM", LOG: "LOG"}.get(
                    unit.types[0] if unit.types else None, "bad"
                )
                self.frames[name] += 1

    def take(self) -> dict[str, int]:
        taken, self.frames = self.frames, {"TELEM": 0, "LOG": 0, "bad": 0}
        return taken


async def command(port: int, line: str) -> dict:
    reader, writer = await asyncio.open_connection(HOST, port)
    writer.write(line.encode() + b"\n")
    reply = json.loads(await reader.readline())
    writer.close()
    print(f"    ctl> {line}")
    return reply


async def main() -> None:
    log_file = Path(tempfile.mkdtemp(prefix="link-emulator-demo-")) / "events.jsonl"
    ground = Ground()
    ground_server = await asyncio.start_server(ground.serve, HOST, 0)
    ground_port = ground_server.sockets[0].getsockname()[1]

    emulator = LinkEmulator(
        EmulatorConfig(
            flight=EndpointConfig("listen", HOST, 0),
            ground=EndpointConfig("connect", HOST, ground_port),
            control=ControlConfig(port=0),
            mode="fprime",
            seed=1234,
            log_file=str(log_file),
        )
    )
    await emulator.start()
    ctl = emulator.control.port
    _, fsw = await asyncio.open_connection(HOST, emulator.endpoints["flight"].port)
    await emulator.endpoints["ground"].connected.wait()

    async def downlink(pairs: int, settle: float = 0.3) -> dict[str, int]:
        fsw.write(b"".join(frame(TELEM) + frame(LOG) for _ in range(pairs)))
        await fsw.drain()
        await asyncio.sleep(settle)
        return ground.take()

    print("1. Clean link: 100 telemetry + 100 event frames")
    print("    ground received", await downlink(100))

    print("2. Downlink limited to 80 kbit/s: 20 kB should take about 2 s")
    await command(ctl, "set downlink.rate_bps 80000")
    await command(ctl, "set downlink.burst_bytes 200")
    start = time.monotonic()
    fsw.write(b"".join(frame(TELEM) + frame(LOG) for _ in range(100)))
    while ground.frames["LOG"] < 100:
        await asyncio.sleep(0.01)
    print(f"    delivered in {time.monotonic() - start:.2f} s", ground.take())
    await command(ctl, "set downlink.rate_bps 0")

    print("3. Drop half of the telemetry frames only (seeded)")
    await command(ctl, "set downlink.target_types TELEM")
    await command(ctl, "set downlink.drop_prob 0.5")
    print("    ground received", await downlink(100))
    await command(ctl, "set downlink.drop_prob 0")
    await command(ctl, "set downlink.target_types none")

    print("4. Corrupt one bit in every frame: the ground's CRC check rejects them")
    await command(ctl, "set downlink.corrupt_prob 1")
    print("    ground received", await downlink(20))
    await command(ctl, "set downlink.corrupt_prob 0")
    ground._deframer = FprimeDeframer()
    ground.take()

    print("5. Com window closed (discard): the connection stays up, data is lost")
    await command(ctl, "window close")
    print("    ground received", await downlink(50))
    await command(ctl, "window open")
    print("    after reopening ", await downlink(50))

    print("6. Com window closed (hold): data is queued and delivered on reopening")
    await command(ctl, "set downlink.closed_action hold")
    await command(ctl, "window close")
    print("    ground received", await downlink(50))
    await command(ctl, "window open")
    await asyncio.sleep(0.3)
    print("    after reopening ", ground.take())
    await command(ctl, "set downlink.closed_action discard")

    print("7. Scheduled windows: open 0.5 s of every 1 s, for 3 s")
    schedule = log_file.with_name("schedule.json")
    schedule.write_text(
        json.dumps({"repeat_period_s": 1.0, "windows": [{"start_s": 0.0, "duration_s": 0.5}]})
    )
    await command(ctl, f"schedule load {schedule}")
    await command(ctl, "window auto")  # leave the manual override of steps 5 and 6
    for _ in range(30):
        fsw.write(frame(TELEM) + frame(LOG))
        await asyncio.sleep(0.1)
    print("    ground received", ground.take(), "of 30 pairs")
    await command(ctl, "schedule clear")

    status = await command(ctl, "status")
    counters = status["downlink"]["counters"]
    print("8. Downlink counters:")
    print("   ", {key: value for key, value in counters.items() if key != "by_type"})
    for name, by_type in counters["by_type"].items():
        print(f"    {name}: {by_type}")
    print("    connections:", {k: v["connected"] for k, v in status["connections"].items()})

    fsw.close()
    await emulator.stop()
    ground_server.close()
    events = [json.loads(line) for line in log_file.read_text().splitlines()]
    kinds: dict[str, int] = {}
    for event in events:
        kinds[event["event"]] = kinds.get(event["event"], 0) + 1
    print(f"9. Event log {log_file}: {kinds}")
    print("    sample:", json.dumps(next(e for e in events if e["event"] == "drop")))


if __name__ == "__main__":
    asyncio.run(main())
