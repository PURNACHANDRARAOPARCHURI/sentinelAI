"""Shared worker plumbing: graceful shutdown + a zero-cost wake-up socket (internal network only)."""

from __future__ import annotations

import asyncio
import signal

import structlog

log = structlog.get_logger()


class Wake:
    """Any TCP connection to `port` sets the event. Lets the API nudge a worker without spending
    Upstash commands, so idle workers can poll Redis rarely."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.event = asyncio.Event()

    async def start(self) -> None:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self.event.set()
            writer.close()

        try:
            await asyncio.start_server(handle, "0.0.0.0", self.port)  # noqa: S104 - docker-internal network only
        except OSError as e:
            log.warning("wake_socket_unavailable", port=self.port, error=str(e))

    async def wait(self, timeout_s: float) -> bool:
        try:
            await asyncio.wait_for(self.event.wait(), timeout=timeout_s)
            return True
        except TimeoutError:
            return False
        finally:
            self.event.clear()


async def poke(host: str, port: int) -> None:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=0.3)
        w.close()
    except Exception:  # noqa: BLE001,S110
        pass


def install_stop(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows dev
            pass
