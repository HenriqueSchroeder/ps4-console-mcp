"""GoldHEN klog (TCP 3232) kept in a numbered ring buffer while the console is on."""

import asyncio
import collections
import logging
import socket
import time
from dataclasses import dataclass

import regex

log = logging.getLogger(__name__)

PORT = 3232
CAPACITY = 20000
MAX_LINE = 4096
GREP_BUDGET = 1.0  # seconds for one search; a careless regex must not freeze the daemon


@dataclass(frozen=True)
class Line:
    seq: int
    at: float
    text: str


def _search(lines: list[Line], grep: str) -> list[Line]:
    pattern = regex.compile(grep)
    deadline = time.monotonic() + GREP_BUDGET
    picked = []
    try:
        for line in lines:
            remaining = max(deadline - time.monotonic(), 0.001)
            if pattern.search(line.text, timeout=remaining):
                picked.append(line)
    except TimeoutError:
        raise ValueError("this regex is too slow: simplify it") from None
    return picked


class KlogBuffer:
    def __init__(self, capacity: int = CAPACITY):
        self.lines: collections.deque[Line] = collections.deque(maxlen=capacity)
        self.next_seq = 1

    def add(self, text: str) -> None:
        self.lines.append(Line(self.next_seq, time.time(), text[:MAX_LINE]))
        self.next_seq += 1

    def since(self, seq: int, grep: str | None, max_lines: int) -> dict:
        oldest = self.lines[0].seq if self.lines else self.next_seq
        picked = [line for line in self.lines if line.seq >= seq]
        if grep:
            picked = _search(picked, grep)
        truncated = len(picked) > max_lines
        picked = picked[-max_lines:]
        return {
            "lines": [f"{line.seq} {line.text}" for line in picked],
            "next": self.next_seq,
            # The caller asked for lines the buffer already dropped.
            "gap": max(seq, 1) < oldest,
            "truncated": truncated,
        }


def enable_keepalive(sock) -> None:
    """A console that crashes or loses power sends no FIN; without keepalive the read would
    block forever and klog would stay silent after the reboot. No read timeout: klog is
    legitimately quiet for long stretches."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for option, value in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 3)):
        if hasattr(socket, option):
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)


class KlogReader:
    def __init__(self, host: str, buffer: KlogBuffer, port: int = PORT, retry: float = 5.0):
        self.host, self.port, self.retry = host, port, retry
        self.buffer = buffer
        self.connected = False

    async def run(self, stopping: asyncio.Event) -> None:
        while not stopping.is_set():
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port, limit=MAX_LINE * 4), 3
                )
            except (TimeoutError, OSError):
                await _wait(stopping, self.retry)
                continue
            enable_keepalive(writer.get_extra_info("socket"))
            self.connected = True
            log.info("klog connected")
            try:
                while not stopping.is_set():
                    read = asyncio.ensure_future(reader.readline())
                    stop = asyncio.ensure_future(stopping.wait())
                    done, _ = await asyncio.wait({read, stop}, return_when=asyncio.FIRST_COMPLETED)
                    if stop in done:
                        read.cancel()
                        break
                    stop.cancel()
                    raw = read.result()
                    if not raw:
                        break
                    self.buffer.add(raw.decode("utf-8", "replace").rstrip("\r\n"))
            except (OSError, ValueError, asyncio.LimitOverrunError) as error:
                log.warning("klog read error: %s", error)
            finally:
                self.connected = False
                writer.close()
                log.info("klog disconnected")
            await _wait(stopping, self.retry)


async def _wait(event: asyncio.Event, secs: float) -> None:
    try:
        await asyncio.wait_for(event.wait(), secs)
    except TimeoutError:
        pass
