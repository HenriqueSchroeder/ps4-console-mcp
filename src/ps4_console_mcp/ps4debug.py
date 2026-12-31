"""Client of ps4debug-NG 1.3.5, the debugger payload (TCP 744).

Written from its source, which differs from its PROTOCOL.md. Two things shape this module: a
command that fails usually closes the connection, which ends the session, and a read of memory
that is not mapped succeeds with zeros. Commands that write memory or registers, or touch the
kernel, are left out on purpose.
"""

import asyncio
import socket
import struct
from dataclasses import dataclass

from .klog import enable_keepalive

PORT = 744
EVENT_PORT = 7550
VERSION = "v1.3.5"
MAGIC = 0xFFAABBCC
SUCCESS = 0x80000000
ALREADY_DEBUG = 0xF0000004

BRANDING = 0xBD000501
PROC_LIST = 0xBDAA0001
PROC_READ = 0xBDAA0002
PROC_MAPS = 0xBDAA0004
ATTACH = 0xBDBB0001
DETACH = 0xBDBB0002
SET_BREAKPOINT = 0xBDBB0003
SET_WATCHPOINT = 0xBDBB0004
THREAD_LIST = 0xBDBB0005
GET_REGS = 0xBDBB0008
CONTINUE = 0xBDBB0010
THREAD_INFO = 0xBDBB0011
STEP_THREAD = 0xBDBB0013

TIMEOUT = 8.0
CONNECT_BACK_TIMEOUT = 5.0
BREAKPOINTS = 30
HARDWARE_SLOTS = 4
EXECUTE, WRITE = 0, 1
LENGTH_CODES = {1: 0, 2: 1, 4: 3, 8: 2}
NO_THREAD = 0xFFFFFFFF
MAX_ITEMS = 65536
MAX_READ = 1024 * 1024

REGS = struct.Struct("<15QIHHIHH5Q")
REG_NAMES = (
    "r15 r14 r13 r12 r11 r10 r9 r8 rdi rsi rbp rbx rdx rcx rax "
    "trapno fs gs err es ds rip cs eflags rsp ss"
).split()
EVENT_SIZE = 1184
EVENT_REGS = 48
EVENT_DEBUG_REGS = 1056
MAP_ENTRY = struct.Struct("<32s3QH")
READABLE = 1

Regs = dict[str, int]


class DebugError(Exception):
    pass


class NotLoaded(DebugError):
    """The console answers, but the payload is not there."""


class SessionLost(DebugError):
    """The connection is gone, and with it the payload's hold on the app."""


@dataclass(frozen=True)
class Mapping:
    start: int
    end: int
    offset: int
    prot: int
    name: str


@dataclass(frozen=True)
class Event:
    thread: int
    signal: int
    regs: Regs
    dr6: int


def unpack_regs(raw: bytes) -> Regs:
    return dict(zip(REG_NAMES, REGS.unpack(raw), strict=True))


def _text(raw: bytes) -> str:
    return raw.split(b"\0")[0].decode("utf-8", "replace")


def parse_event(raw: bytes) -> Event:
    thread, status = struct.unpack_from("<II", raw)
    regs = unpack_regs(raw[EVENT_REGS : EVENT_REGS + REGS.size])
    (dr6,) = struct.unpack_from("<Q", raw, EVENT_DEBUG_REGS + 6 * 8)
    return Event(thread, status >> 8 & 0xFF, regs, dr6)


class Client:
    def __init__(self, host: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.host = host
        self.port = PORT
        self._reader, self._writer = reader, writer
        self._events: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
        self._lock = asyncio.Lock()
        self.lost = False

    @classmethod
    async def connect(cls, host: str, port: int = PORT) -> "Client":
        try:
            streams = await asyncio.wait_for(asyncio.open_connection(host, port), 3)
        except ConnectionRefusedError:
            raise NotLoaded("the debugger is not loaded on the console") from None
        except (TimeoutError, OSError) as error:
            raise DebugError(f"the debugger does not answer on port {port}: {error}") from None
        enable_keepalive(streams[1].get_extra_info("socket"))
        client = cls(host, *streams)
        client.port = port
        try:
            await client._check_version()
        except BaseException:
            client.close()
            raise
        return client

    def close(self) -> None:
        """The payload lets the app run when the connection closes."""
        self.lost = True
        self._writer.close()
        if self._events:
            self._events[1].close()

    async def _check_version(self) -> None:
        async with self._exchange(BRANDING):
            size = await self._u32()
            if size > 256:
                raise DebugError("this is not ps4debug-NG")
            brand = _text(await self._read(size))
        if not (brand.startswith("ps4debug-NG") and brand.endswith(VERSION)):
            raise DebugError(f"the console runs {brand!r}, but only ps4debug-NG {VERSION} is known")

    # A reply left half read would be taken as the answer to the next command, so anything
    # that interrupts an exchange, cancelling included, ends the connection.
    def _exchange(self, command: int, body: bytes = b"", timeout: float = TIMEOUT) -> "_Exchange":
        return _Exchange(self, struct.pack("<III", MAGIC, command, len(body)) + body, timeout)

    async def _read(self, size: int) -> bytes:
        return await self._reader.readexactly(size)

    async def _u32(self) -> int:
        return struct.unpack("<I", await self._read(4))[0]

    async def _status(self) -> None:
        if (status := await self._u32()) != SUCCESS:
            raise _Refused(status)

    async def _call(self, command: int, body: bytes = b"", what: str = "the command") -> None:
        async with self._exchange(command, body):
            status = await self._u32()
        if status != SUCCESS:
            raise DebugError(f"the debugger refused {what} ({status:#x})")

    async def _count(self) -> int:
        if (count := await self._u32()) > MAX_ITEMS:
            raise DebugError(f"absurd list of {count} items")
        return count

    async def processes(self) -> list[tuple[str, int]]:
        async with self._exchange(PROC_LIST):
            await self._status()
            raw = await self._read(36 * await self._count())
        return [(_text(name), pid) for name, pid in struct.iter_unpack("<32si", raw)]

    async def maps(self, pid: int) -> list[Mapping]:
        async with self._exchange(PROC_MAPS, struct.pack("<I", pid)):
            await self._status()
            raw = await self._read(MAP_ENTRY.size * await self._count())
        return [
            Mapping(start, end, offset, prot, _text(name))
            for name, start, end, offset, prot in MAP_ENTRY.iter_unpack(raw)
            if end > start
        ]

    async def read(self, pid: int, address: int, size: int) -> bytes:
        """Check the address against `maps` first: outside them this returns zeros."""
        if not 0 < size <= MAX_READ or not 0 <= address < 1 << 64:
            raise DebugError("bad memory range")
        async with self._exchange(PROC_READ, struct.pack("<IQI", pid, address, size)):
            await self._status()
            return await self._read(size)

    async def attach(self, pid: int, event_port: int = EVENT_PORT) -> None:
        """The app keeps running, and no event says that it was attached."""
        local, *_ = self._writer.get_extra_info("sockname")
        peer, *_ = self._writer.get_extra_info("peername")
        arrived: asyncio.Future = asyncio.get_running_loop().create_future()

        def on_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            if writer.get_extra_info("peername")[0] != peer or arrived.done():
                writer.close()
                return
            arrived.set_result((reader, writer))

        try:
            server = await asyncio.start_server(on_connection, local, event_port)
        except OSError as error:
            raise DebugError(f"cannot listen on port {event_port}: {error}") from None
        port = server.sockets[0].getsockname()[1]
        body = struct.pack("<I4sI", pid, socket.inet_aton(local), port)
        blocked = (
            f"the console could not connect back to {local}:{port}. If a firewall is on, allow "
            f"it, for example: sudo ufw allow from {peer} to any port {port} proto tcp"
        )
        try:
            async with self._exchange(ATTACH, body, CONNECT_BACK_TIMEOUT):
                status = await self._u32()
                if status == SUCCESS:
                    self._events = await asyncio.wait_for(arrived, CONNECT_BACK_TIMEOUT)
                elif status != ALREADY_DEBUG:  # it connects back before touching the app
                    await asyncio.wait([arrived], timeout=0.2)
        except SessionLost:
            if arrived.done() and not arrived.cancelled():
                raise
            raise DebugError(blocked) from None
        finally:
            server.close()
            if not self._events and arrived.done() and not arrived.cancelled():
                arrived.result()[1].close()
        if status != SUCCESS:
            self.close()
            if status == ALREADY_DEBUG:
                raise DebugError("another client is already debugging on this console")
            if not arrived.done():
                raise DebugError(blocked)
            raise DebugError(f"the debugger could not attach to process {pid}")
        enable_keepalive(self._events[1].get_extra_info("socket"))
        await self.forget_step()  # of a session cut in the middle of one

    async def event(self) -> Event:
        """The next stop. Cancelling loses nothing."""
        if not self._events:
            raise DebugError("not attached")
        try:
            return parse_event(await self._events[0].readexactly(EVENT_SIZE))
        except (OSError, EOFError):
            raise SessionLost("the debugger closed the connection") from None

    async def detach(self) -> None:
        await self._call(DETACH, what="to detach")

    async def threads(self) -> list[int]:
        async with self._exchange(THREAD_LIST):
            await self._status()
            count = await self._count()
            return list(struct.unpack(f"<{count}I", await self._read(4 * count)))

    async def thread_name(self, thread: int) -> str:
        async with self._exchange(THREAD_INFO, struct.pack("<I", thread)):
            await self._status()
            return _text((await self._read(40))[8:])

    async def regs(self, thread: int) -> Regs:
        """Only of a thread in `threads`: any other ends the session."""
        async with self._exchange(GET_REGS, struct.pack("<I", thread)):
            await self._status()
            return unpack_regs(await self._read(REGS.size))

    async def set_breakpoint(self, slot: int, address: int | None) -> None:
        body = struct.pack("<IIQ", slot, address is not None, address or 0)
        await self._call(SET_BREAKPOINT, body, "the breakpoint")

    async def set_hardware(self, slot: int, address: int | None, kind: int = 0, size: int = 1):
        """For the threads there are now: later ones do not get it."""
        fields = (LENGTH_CODES[size], kind, address or 0)
        body = struct.pack("<IIIIQ", slot, address is not None, *fields)
        await self._call(SET_WATCHPOINT, body, "the hardware breakpoint")

    async def resume(self) -> None:
        await self._call(CONTINUE, struct.pack("<I", 0), "to continue")

    async def forget_step(self) -> None:
        """During a step the payload drops the events of every other thread. Stepping a thread
        that does not exist is refused, and ends that."""
        async with self._exchange(STEP_THREAD, struct.pack("<I", NO_THREAD)):
            await self._u32()

    async def step(self, thread: int) -> None:
        await self._call(STEP_THREAD, struct.pack("<I", thread), "to step")


class _Refused(Exception):
    def __init__(self, status: int):
        self.status = status


class _Exchange:
    """One command and its reply, alone on the connection."""

    def __init__(self, client: Client, request: bytes, timeout: float):
        self.client, self.request = client, request
        self.timeout = asyncio.timeout(timeout)

    async def __aenter__(self) -> None:
        await self.client._lock.acquire()
        try:
            if self.client.lost:
                raise SessionLost("the connection to the debugger is closed")
            await self.timeout.__aenter__()
        except BaseException:
            self.client._lock.release()
            raise
        self.client._writer.write(self.request)

    async def __aexit__(self, kind, error, traceback) -> None:
        try:
            if kind:
                self.client.close()
            try:
                await self.timeout.__aexit__(kind, error, traceback)
            except TimeoutError:
                raise SessionLost("the debugger stopped answering") from None
            if isinstance(error, _Refused):
                raise SessionLost(f"the debugger refused and hung up ({error.status:#x})") from None
            if isinstance(error, (OSError, EOFError)):
                raise SessionLost("the debugger closed the connection") from None
        finally:
            self.client._lock.release()
