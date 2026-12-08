#!/usr/bin/env python3
"""Measure the maximum loopback throughput of fprime-link-emulator.

Runs the emulator as a separate process (as in real use), pushes data through it over
127.0.0.1 for a fixed time and reports the delivered rate.

    python examples/benchmark.py [--seconds 5]
"""

from __future__ import annotations

import argparse
import asyncio
import socket
import struct
import subprocess
import sys
import time

from fprime_gds.common.communication.framing import FpFramerDeframer

HOST = "127.0.0.1"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


async def measure(mode: str, frame_size: int, seconds: float, log_forwards: bool) -> float:
    received = 0

    async def sink(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal received
        while data := await reader.read(1 << 18):
            received += len(data)

    server = await asyncio.start_server(sink, HOST, 0)
    flight_port = free_port()
    arguments = [
        sys.executable, "-m", "fprime_link_emulator.cli", "--quiet",
        "--flight", f"listen:{HOST}:{flight_port}",
        "--ground", f"connect:{HOST}:{server.sockets[0].getsockname()[1]}",
        "--mode", mode, "--control", "off",
        "--log-file", "/dev/null" if log_forwards else "none",
    ]  # fmt: skip
    process = subprocess.Popen(arguments)
    try:
        for _ in range(100):
            try:
                _, writer = await asyncio.open_connection(HOST, flight_port)
                break
            except OSError:
                await asyncio.sleep(0.05)
        block = FpFramerDeframer().frame(struct.pack(">H", 1) + bytes(frame_size - 14)) * (
            65536 // frame_size
        )
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            writer.write(block)
            await writer.drain()
        elapsed = time.monotonic() - start
        writer.close()
        return received * 8 / elapsed / 1e6
    finally:
        process.terminate()
        process.wait()
        server.close()


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", type=float, default=5.0)
    args = parser.parse_args()
    print(f"{'mode':8}{'frame bytes':>12}{'event log':>11}{'Mbit/s':>9}{'frames/s':>10}")
    for mode, size, log in (
        ("raw", 1024, False),
        ("raw", 1024, True),
        ("fprime", 1024, False),
        ("fprime", 1024, True),
        ("fprime", 128, False),
        ("fprime", 128, True),
    ):
        rate = await measure(mode, size, args.seconds, log)
        frames = rate * 1e6 / 8 / size
        print(f"{mode:8}{size:>12}{'on' if log else 'off':>11}{rate:>9.0f}{frames:>10.0f}")


if __name__ == "__main__":
    asyncio.run(main())
