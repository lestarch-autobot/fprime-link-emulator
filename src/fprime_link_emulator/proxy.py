"""asyncio sockets around the emulator core: endpoints, readers, senders, com window."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from typing import Any

from .config import DIRECTIONS, EmulatorConfig, EndpointConfig
from .control import CommandInterpreter, ControlServer
from .core import EmulatorCore
from .eventlog import EventLog

LOGGER = logging.getLogger("fprime_link_emulator")

READ_SIZE = 65536
LOG_FLUSH_INTERVAL_S = 0.5
WINDOW_POLL_S = 30.0
LISTEN_RETRY_S = 1.0

# direction -> (source endpoint, destination endpoint)
ROUTES = {"downlink": ("flight", "ground"), "uplink": ("ground", "flight")}


class Endpoint:
    """One side of the link: a TCP listener or a reconnecting TCP connector.

    At most one connection is current. A listener that accepts a second connection drops
    the first, so a peer that restarted without closing is not locked out.
    """

    def __init__(
        self, name: str, config: EndpointConfig, reconnect_interval_s: float, log: EventLog
    ) -> None:
        self.name = name
        self.config = config
        self.port: int | None = None
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.connected = asyncio.Event()
        self._lost = asyncio.Event()
        self._allowed = asyncio.Event()
        self._allowed.set()
        self._reconnect_interval = reconnect_interval_s
        self._log = log
        self._server: asyncio.AbstractServer | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self.config.mode == "listen":
            await self._listen(self.config.port)
        else:
            self.port = self.config.port
            self._task = asyncio.create_task(self._connect_loop())

    async def _listen(self, port: int) -> None:
        self._server = await asyncio.start_server(self._accepted, self.config.host, port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def set_allowed(self, allowed: bool, reason: str = "link down") -> None:
        """Allow or refuse the connection of this endpoint. Refused, the current connection is
        dropped and no other is accepted or made: the peer sees the link go and stay down."""
        if allowed == self._allowed.is_set():
            return
        if allowed:
            if self.config.mode == "listen":
                assert self.port is not None
                await self._listen(self.port)
            self._allowed.set()
        else:
            self._allowed.clear()
            if self._server is not None:
                self._server.close()
                self._server = None
            self.drop(reason)

    @property
    def allowed(self) -> bool:
        return self._allowed.is_set()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        if self._server is not None:
            self._server.close()
        self.drop()
        if self._server is not None:
            await self._server.wait_closed()

    async def _accepted(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not self._allowed.is_set():
            writer.close()  # accepted as the listener closed
            return
        self._attach(reader, writer)

    async def _connect_loop(self) -> None:
        while True:
            await self._allowed.wait()
            try:
                reader, writer = await asyncio.open_connection(self.config.host, self.config.port)
            except OSError:
                await asyncio.sleep(self._reconnect_interval)
                continue
            if not self._allowed.is_set():
                writer.close()  # connected as the link went down
                continue
            self._lost.clear()
            self._attach(reader, writer)
            await self._lost.wait()
            await asyncio.sleep(self._reconnect_interval)

    def _attach(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.writer is not None:
            self.lost(self.writer, reason="replaced")
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.reader, self.writer = reader, writer
        self.connected.set()
        peer = _peer(writer)
        self._log.event("connect", endpoint=self.name, peer=peer)
        LOGGER.info("%s endpoint connected: %s", self.name, peer)

    def lost(self, writer: asyncio.StreamWriter, reason: str = "closed") -> None:
        """Forget ``writer`` if it is the current connection."""
        if writer is not self.writer:
            return
        peer = _peer(writer)
        writer.close()
        self.reader = self.writer = None
        self.connected.clear()
        self._lost.set()
        self._log.event("disconnect", endpoint=self.name, peer=peer, reason=reason)
        LOGGER.info("%s endpoint disconnected (%s): %s", self.name, reason, peer)

    def drop(self, reason: str = "closed") -> None:
        if self.writer is not None:
            self.lost(self.writer, reason)

    def status(self) -> dict[str, Any]:
        return {
            "mode": self.config.mode,
            "address": f"{self.config.host}:{self.port}",
            "allowed": self._allowed.is_set(),
            "connected": self.writer is not None,
            "peer": _peer(self.writer) if self.writer is not None else None,
        }


def _peer(writer: asyncio.StreamWriter) -> str | None:
    peer = writer.get_extra_info("peername")
    return f"{peer[0]}:{peer[1]}" if peer else None


class LinkEmulator:
    """The running proxy: two endpoints, a shaper per direction and the control channel."""

    def __init__(self, config: EmulatorConfig, log: EventLog | None = None) -> None:
        self.config = config
        self.log = log if log is not None else EventLog.open(config.log_file, config.log_forwards)
        self.core = EmulatorCore(config, self.log)
        self.endpoints = {
            "flight": Endpoint("flight", config.flight, config.reconnect_interval_s, self.log),
            "ground": Endpoint("ground", config.ground, config.reconnect_interval_s, self.log),
        }
        self.control: ControlServer | None = None
        self._kick = {direction: asyncio.Event() for direction in DIRECTIONS}
        self._space = {direction: asyncio.Event() for direction in DIRECTIONS}
        self._paused = dict.fromkeys(DIRECTIONS, False)
        self._window_kick = asyncio.Event()
        self._flight_down = False
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    async def start(self) -> None:
        self.core.load_initial_schedule(self._now())
        for endpoint in self.endpoints.values():
            await endpoint.start()
        if self.config.control.enabled:
            interpreter = CommandInterpreter(
                self.core,
                clock=self._now,
                on_change=self._changed,
                on_shutdown=self._stop.set,
                connections=self.connections,
            )
            self.control = ControlServer(self.config.control, interpreter)
            await self.control.start()
        self._tasks = [asyncio.create_task(self._window_task())]
        self._tasks.append(asyncio.create_task(self._flush_task()))
        for direction in DIRECTIONS:
            self._tasks.append(asyncio.create_task(self._reader(direction)))
            self._tasks.append(asyncio.create_task(self._sender(direction)))

    async def run(self) -> None:
        """Start, run until ``shutdown`` (or ``request_stop``), then stop."""
        await self.start()
        try:
            await self._stop.wait()
        finally:
            await self.stop()

    def request_stop(self) -> None:
        self._stop.set()

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        if self.control is not None:
            await self.control.stop()
        for endpoint in self.endpoints.values():
            await endpoint.stop()
        self.log.close()

    def connections(self) -> dict[str, Any]:
        return {name: endpoint.status() for name, endpoint in self.endpoints.items()}

    def _changed(self) -> None:
        """A command changed settings or the window: re-evaluate everything."""
        self._window_kick.set()
        for kick in self._kick.values():
            kick.set()

    async def _reader(self, direction: str) -> None:
        source = self.endpoints[ROUTES[direction][0]]
        destination = self.endpoints[ROUTES[direction][1]]
        shaper = self.core.shapers[direction]
        space = self._space[direction]
        while True:
            await source.connected.wait()
            reader, writer = source.reader, source.writer
            assert reader is not None and writer is not None
            try:
                while True:
                    if shaper.full:
                        # Back-pressure: stop reading until the sender drains the queue
                        space.clear()
                        self._paused[direction] = True
                        self._kick[direction].set()
                        await space.wait()
                        self._paused[direction] = False
                        shaper.resume(self._now())
                        continue
                    data = await reader.read(READ_SIZE)
                    if not data:
                        break
                    shaper.ingest(data, self._now())
                    self._kick[direction].set()
            except (ConnectionError, OSError):
                pass
            finally:
                self._paused[direction] = False
            shaper.source_closed(self._now())
            self._kick[direction].set()
            source.lost(writer)
            # a connection the emulator dropped itself is the link going down, not the peer closing
            if self.config.propagate_close and source.allowed:
                destination.drop(reason="peer closed")

    async def _sender(self, direction: str) -> None:
        destination = self.endpoints[ROUTES[direction][1]]
        shaper = self.core.shapers[direction]
        kick = self._kick[direction]
        space = self._space[direction]
        while True:
            writer = destination.writer
            if writer is None:
                if not (self._flight_down and destination is self.endpoints["flight"]):
                    await destination.connected.wait()
                    continue
                # the flight link is down: keep discarding, so that nothing waits for the next pass
            kick.clear()
            now = self._now()
            # While reading is paused a partial frame is expected to wait; only release it
            # when nothing else can make room.
            if not self._paused[direction] or shaper.queued_bytes == 0:
                shaper.tick(now)
            chunks, wake = shaper.poll(now, self.core.window.is_open(now))
            if not shaper.full:
                space.set()
            if chunks and writer is None:
                continue
            if chunks:
                assert writer is not None
                try:
                    writer.write(b"".join(chunks))
                    await writer.drain()
                except (ConnectionError, OSError):
                    destination.lost(writer)
                continue
            timeout = None if wake is None else max(0.0, wake - now)
            if shaper.pending_bytes:
                frame_timeout = self.config.frame_timeout_s
                timeout = frame_timeout if timeout is None else min(timeout, frame_timeout)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(kick.wait(), timeout)

    async def _window_task(self) -> None:
        window = self.core.window
        while True:
            self._window_kick.clear()
            now = self._now()
            state = window.transition(now)
            if state is not None:
                name = "open" if state else "closed"
                self.log.event("window", state=name, source=window.source(now))
                LOGGER.info("com window %s (%s)", name, window.source(now))
                for kick in self._kick.values():
                    kick.set()
            down = window.is_down(now)
            retry = False
            if down != self._flight_down:
                try:
                    await self.endpoints["flight"].set_allowed(not down)
                except OSError as error:
                    # the flight port could not be listened on again: stay down and try again
                    retry = True
                    self.log.event("flight_link", state="down", error=str(error))
                    LOGGER.error("flight link cannot come up: %s", error)
                else:
                    self._flight_down = down
                    self.log.event("flight_link", state="down" if down else "up")
                    LOGGER.info("flight link %s", "down" if down else "up")
                    for kick in self._kick.values():
                        kick.set()
            change = window.next_change(now)
            # a pass plan changes on the wall clock: wake often enough to follow a clock step
            timeout = None if change is None else min(WINDOW_POLL_S, max(0.001, change - now))
            if retry:
                timeout = LISTEN_RETRY_S if timeout is None else min(timeout, LISTEN_RETRY_S)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._window_kick.wait(), timeout)

    async def _flush_task(self) -> None:
        while True:
            await asyncio.sleep(LOG_FLUSH_INTERVAL_S)
            self.log.flush()
