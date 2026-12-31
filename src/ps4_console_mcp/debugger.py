"""The debugging session: gdb on one side, the bridge to the console on the other.

There is one at a time and it belongs to the daemon, so it outlives a tool call. The app is
never left frozen: it is let go when gdb dies, when the daemon leaves, and when it stays
stopped with nobody asking anything. If the network goes down first, that is written on disk
and done as soon as the console can be reached.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import stat
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config, payload
from .gdb import Gdb, check_expression, check_text, quote
from .gdbstub import GdbServer, Target
from .ps4debug import EVENT_PORT, PORT, Client, DebugError, NotLoaded, SessionLost

log = logging.getLogger(__name__)

IDLE_STOPPED = 120.0
RECOVER_EVERY = 15.0
APP = "eboot.bin"
IMAGE = "executable"  # how the console names the app's own memory
MAX_PROGRAM = 200 * 1024 * 1024
READ_CHUNK = 256 * 1024
MAX_FRAMES = 20
MAX_VALUE = 600
MAX_PRINT = 8000
PAUSED = "SIGINT"
FILE_LINE = re.compile(r"([^:]+):([0-9]{1,7})")
STEPS = {"into": "-exec-step", "over": "-exec-next", "out": "-exec-finish"}
NO_SESSION = "nothing is being debugged: call debug_attach"


@dataclass
class Program:
    text: bytes
    text_address: int
    start: int  # lowest address, before it is moved to where it runs
    has_lines: bool


def parse_program(content: bytes) -> Program:
    """The parts of an x86-64 ELF file that tell whether it is what is running."""
    try:
        if content[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<H", content, 18)[0] != 62:
            raise ValueError("elf is not an x86-64 program (use the .elf, not the eboot.bin)")
        programs, sections = struct.unpack_from("<QQ", content, 32)
        size, count, section_size, section_count, names = struct.unpack_from("<5H", content, 54)
        loaded = []
        for index in range(count):
            kind, *_ = struct.unpack_from("<I", content, programs + index * size)
            if kind == 1:
                loaded.append(struct.unpack_from("<Q", content, programs + index * size + 16)[0])
        headers = [
            struct.unpack_from("<IIQQQQ", content, sections + index * section_size)
            for index in range(section_count)
        ]
        found = {}
        for name, _, _, address, offset, length in headers:
            begin = headers[names][4] + name
            found[content[begin : content.index(b"\0", begin)]] = address, offset, length
        address, offset, length = found[b".text"]
        text = content[offset : offset + length]
        if not text or len(text) != length:
            raise ValueError("elf is cut short")
        return Program(text, address, min(loaded) & ~0xFFF, b".debug_line" in found)
    except (struct.error, IndexError, KeyError) as error:
        raise ValueError(f"elf is damaged or has no symbols ({error!r})") from None


def copy_program(path: object, copy: Path) -> Program:
    """gdb gets a private copy, which a new build cannot change under its feet."""
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("elf must be an absolute path")
    try:
        # Opening a pipe would otherwise wait for a writer.
        with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError(f"not a file of this user: {path}")
            if info.st_size > MAX_PROGRAM:
                raise ValueError(f"larger than {MAX_PROGRAM >> 20} MB: {path}")
            content = file.read(MAX_PROGRAM)
    except OSError as error:
        raise ValueError(f"cannot read {path}: {error.strerror}") from None
    program = parse_program(content)
    copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    copy.unlink(missing_ok=True)
    with open(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(content)
    return program


def location(text: object) -> str:
    """Options for -break-insert. Spelled out like this, gdb takes the name as it is, without
    looking for conditions in it."""
    text = check_text(text, "location")
    if match := FILE_LINE.fullmatch(text):
        return f"--source {quote(match[1])} --line {match[2]}"
    return f"--function {quote(text)}"


def _cut(text: str, size: int = MAX_VALUE) -> str:
    return text if len(text) <= size else f"{text[:size]}... ({len(text)} characters)"


def _place(frame: dict) -> str:
    name = frame.get("func", "??")
    if "line" in frame:
        return f"{name} at {os.path.basename(frame.get('file', '?'))}:{frame['line']}"
    return f"{name} at {frame.get('addr', '?')}"


@dataclass(eq=False)
class Session:
    elf: str
    stop_at: str
    target: Target
    server: GdbServer
    gdb: Gdb
    points: dict[tuple[str, str], str] = field(default_factory=dict)  # (kind, text): gdb's number
    why: str = ""  # we ended it
    last_use: float = field(default_factory=time.monotonic)
    closing: asyncio.Task | None = None

    @property
    def stopped(self) -> bool:
        return self.gdb.stopped.is_set()


class Debugger:
    def __init__(self, host: str, port: int = PORT, event_port: int = EVENT_PORT):
        self.host, self.port, self.event_port = host, port, event_port
        # Held while gdb is asked something, not while the app runs: another call may pause it.
        self.lock = asyncio.Lock()
        self.session: Session | None = None
        self.ended = ""  # how the last session finished
        self._attaching: asyncio.Task | None = None

    @property
    def active(self) -> bool:
        return self.session is not None or self.lock.locked()

    # Beginning and end

    async def load(self) -> bool:
        async with self.lock:
            return await self._whole(payload.load(self.host, self.port))

    async def attach(self, elf: object, stop_at: object, timeout: float) -> dict:
        place = location(stop_at)
        async with self.lock:
            if self.session:
                raise DebugError("already debugging: debug_detach first")
            self._attaching = asyncio.ensure_future(self._attach(elf, stop_at, place, timeout))
            try:
                self.session = await self._attaching
            finally:
                self._attaching = None
            self.ended = ""
            return await self._describe(self.session)

    async def _attach(self, elf, stop_at: str, place: str, timeout: float) -> Session:
        copy = config.cache_dir() / "debugged.elf"
        gdb = client = target = None
        free = True
        try:
            await self._recover()
            program = await asyncio.to_thread(copy_program, elf, copy)
            client = await Client.connect(self.host, self.port)
            pid, base = await self._find(client, program)
            gdb = await Gdb.start()
            await gdb.console(f"symbol-file -o {base - program.start:#x} {quote(str(copy))}")
            pause_at = await self._address(gdb, place, stop_at)
            self._remember(pid)
            free = False
            try:
                await client.attach(pid, self.event_port)
            except SessionLost:
                raise
            except DebugError:
                free = True
                raise
            target = Target(client, pid, pause_at)
            await target.pause()
            try:
                await asyncio.wait_for(target.wait(), timeout)
            except TimeoutError:
                raise DebugError(
                    f"the app did not get to {stop_at} in {timeout:g} s, so it was let go: "
                    "pick a function that runs all the time, like the one that draws a frame"
                ) from None
            server = GdbServer(target)
            path = config.runtime_dir() / "gdb.sock"
            await server.start(path)
            try:
                # Taken as it is up to the end of the line, quotes included.
                await gdb.command(f"-target-select remote {path}")
            except BaseException:
                await server.stop()
                free = server.released
                raise
        except BaseException:
            if target and not client.lost:
                with contextlib.suppress(DebugError):
                    await target.detach()
                    free = True
            if client:
                client.close()
            if gdb:
                await gdb.close()
            copy.unlink(missing_ok=True)
            if free:
                self._forget()
            raise
        session = Session(str(elf), stop_at, target, server, gdb)
        session.closing = asyncio.create_task(self._close(session, copy))
        log.info("debugging process %d", pid)
        return session

    async def _find(self, client: Client, program: Program) -> tuple[int, int]:
        """The open app that runs this very program, and where in memory it is."""
        apps = [pid for name, pid in await client.processes() if name == APP]
        for pid in apps:
            starts = [area.start for area in await client.maps(pid) if area.name == IMAGE]
            if starts and await self._runs(client, pid, min(starts), program):
                return pid, min(starts)
        if not apps:
            raise DebugError("no app is open on the console: open it first")
        raise DebugError(
            "the open app was not built from this elf: its code is different. Install the pkg "
            "made in the same build, open it and try again"
        )

    async def _runs(self, client: Client, pid: int, base: int, program: Program) -> bool:
        address = base - program.start + program.text_address
        for offset in range(0, len(program.text), READ_CHUNK):
            expected = program.text[offset : offset + READ_CHUNK]
            if await client.read(pid, address + offset, len(expected)) != expected:
                return False
        return True

    async def _address(self, gdb: Gdb, place: str, name: str) -> int:
        found = (await gdb.command(f"-break-insert {place}"))["bkpt"]
        await gdb.command(f"-break-delete {found['number']}")
        if not found.get("addr", "").startswith("0x"):
            raise DebugError(f"{name} is in more than one place: use file:line")
        return int(found["addr"], 16)

    async def detach(self, why: str = "detached") -> str | None:
        """Returns how it ended, or None when nothing was being debugged."""
        async with self.lock:
            return await self._whole(self._detach(why))

    async def _detach(self, why: str) -> str | None:
        if not (session := self.session):
            return None
        session.why = why
        await session.server.stop()
        await session.closing
        return self.ended

    async def _close(self, session: Session, copy: Path) -> None:
        """Whoever ended it, everything goes away here."""
        server = session.server
        await server.done.wait()
        await session.gdb.close()
        await asyncio.to_thread(copy.unlink, missing_ok=True)
        if server.released:
            self._forget()
        if server.ended == "detached":
            self.ended = session.why or "gdb ended, so the app was let go"
        elif server.released:
            self.ended = "the app ended"
        else:
            self.ended = (
                f"{server.ended}. If the app is frozen, it is let go when the console answers"
            )
        self.session = None
        log.info("debugging over: %s", self.ended)

    # The app is not left behind

    def _remember(self, pid: int) -> None:
        path = config.debug_session_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps({"host": self.host, "pid": pid}))

    def _forget(self) -> None:
        config.debug_session_path().unlink(missing_ok=True)

    async def _recover(self) -> None:
        """Lets go of an app that a lost session may have left stopped."""
        try:
            left = json.loads(config.debug_session_path().read_text())
            host, pid = config.check_host(left["host"]), int(left["pid"])
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, config.ConfigError):
            self._forget()
            return
        try:
            client = await Client.connect(host, self.port)
        except NotLoaded:  # the console restarted, and the app with it
            self._forget()
            return
        except DebugError as error:
            log.info("the last session is still to be closed: %s", error)
            return
        try:
            if pid in [number for _, number in await client.processes()]:
                await client.detach()
                log.info("closed the last session")
        except SessionLost:
            return
        except DebugError:
            pass  # refused: nothing is attached
        finally:
            client.close()
        self._forget()

    async def run(self, stopping: asyncio.Event) -> None:
        recover_at = 0.0
        while not stopping.is_set():
            now = time.monotonic()
            if not self.active:
                if now >= recover_at and config.debug_session_path().exists():
                    recover_at = now + RECOVER_EVERY
                    async with self.lock:
                        if not self.session:
                            await self._recover()
            elif self._forgotten(now):
                await self.detach(
                    f"the app was stopped for {IDLE_STOPPED:.0f} s without a debug call, so it "
                    "was let go"
                )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), min(1, IDLE_STOPPED / 4))
        if self._attaching:
            self._attaching.cancel()
        await self.detach("the daemon stopped")

    def _forgotten(self, now: float) -> bool:
        session = self.session
        if not session or not session.stopped or self.lock.locked():
            return False
        return now - max(session.last_use, session.gdb.stopped_at) > IDLE_STOPPED

    # Asking

    @staticmethod
    async def _whole(work):
        """Cancelling the caller does not cut an exchange in half."""
        task = asyncio.ensure_future(work)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    def _current(self) -> Session:
        if not self.session:
            raise DebugError(
                f"{NO_SESSION} (last time: {self.ended})" if self.ended else NO_SESSION
            )
        self.session.last_use = time.monotonic()
        return self.session

    def _stopped(self) -> Session:
        session = self._current()
        if not session.stopped:
            raise DebugError("the app is running: use debug_wait or debug_pause first")
        return session

    async def _ask(self, work) -> dict:
        """`work` is called with the session, which is stopped."""
        async with self.lock:
            session = self._stopped()
            try:
                return await self._whole(work(session))
            finally:
                session.last_use = time.monotonic()

    async def go(self, command: str, timeout: float) -> dict:
        async with self.lock:
            session = self._stopped()
            if session.target.fatal:
                raise DebugError(
                    f"the app crashed with {session.target.fatal} and cannot go on: look around, "
                    "then debug_detach"
                )
            session.server.refusal = ""
            await self._whole(session.gdb.run(command))
        result = await self._until_stop(session, timeout)
        if error := session.gdb.stop.get("error") or session.server.refusal:
            if result["state"] == "stopped":
                raise DebugError(error)
        return result

    async def resume(self, timeout: float) -> dict:
        return await self.go("-exec-continue", timeout)

    async def step(self, kind: object, timeout: float) -> dict:
        if not isinstance(kind, str) or kind not in STEPS:
            raise ValueError(f"kind must be one of {', '.join(STEPS)}")
        return await self.go(STEPS[kind], timeout)

    async def wait(self, timeout: float) -> dict:
        return await self._until_stop(self._current(), timeout)

    async def pause(self, timeout: float) -> dict:
        async with self.lock:
            session = self._current()
            if not session.stopped:
                await self._whole(session.gdb.command("-exec-interrupt"))
        return await self._until_stop(session, timeout)

    async def _until_stop(self, session: Session, timeout: float) -> dict:
        stopped = asyncio.create_task(session.gdb.stopped.wait())
        try:
            await asyncio.wait(
                {stopped, session.closing}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            stopped.cancel()
        if session.gdb.stop.get("reason", "").startswith("exited"):
            await asyncio.wait({session.closing})
        async with self.lock:
            session.last_use = time.monotonic()
            if self.session is not session:
                return {"state": "ended", "why": self.ended}
            if not session.stopped:
                return {"state": "running"}
            return await self._whole(self._describe(session))

    async def state(self, thread: int | None, frame: int) -> dict:
        async with self.lock:
            session = self._current()
            if not session.stopped:
                return {"state": "running", "breakpoints": self._points(session)}

        async def look(session: Session) -> dict:
            found = await self._describe(session, thread, frame)
            threads = (await session.gdb.command("-thread-info"))["threads"]
            found["threads"] = [
                f"{one['id']} {one.get('details', '')}: {_place(one['frame'])}" for one in threads
            ]
            return {**found, "breakpoints": self._points(session)}

        return await self._ask(look)

    async def print(self, expression: object, thread: int | None, frame: int) -> dict:
        text = check_expression(expression)

        async def look(session: Session) -> dict:
            where = self._where(session, thread, frame)
            return {"value": _cut(await self._value(session, where, text), MAX_PRINT)}

        return await self._ask(look)

    # Breakpoints and watchpoints

    async def break_at(self, place: object, remove: bool) -> dict:
        options = location(place)
        text = place.strip()

        async def insert(session: Session) -> tuple[str, dict]:
            found = (await session.gdb.command(f"-break-insert {options}"))["bkpt"]
            places = found.get("locations") or [found]
            return found["number"], {"at": [_place(one) for one in places]}

        return await self._ask(lambda session: self._point(session, "break", text, remove, insert))

    async def watch(self, expression: object, thread, frame: int, remove: bool) -> dict:
        text = check_expression(expression)

        async def insert(session: Session) -> tuple[str, dict]:
            # The address is watched, not the expression: gdb would follow every pointer in it
            # with one more register, and check a variable of a function at each return.
            where = self._where(session, thread, frame)
            address = int(await self._value(session, where, f"(unsigned long)&({text})"))
            size = int(await self._value(session, where, f"sizeof({text})"))
            if size not in (1, 2, 4, 8) or address % size:
                raise DebugError(
                    f"{text} has {size} bytes at {address:#x}, and only aligned 1, 2, 4 or 8 can "
                    "be watched: pick one field"
                )
            gdb = session.gdb
            variable = await gdb.command(f"-var-create {where} - * {quote(text)}")
            await gdb.command(f"-var-delete {variable['name']}")
            watched = quote(f"{{{variable['type']}}} {address:#x}")
            number = (await gdb.command(f"-break-watch {watched}"))["wpt"]["number"]
            table = (await gdb.command(f"-break-info {number}"))["BreakpointTable"]["body"]
            if [row["type"] for row in table] != ["hw watchpoint"]:
                # It would run the app one instruction at a time.
                await gdb.command(f"-break-delete {number}")
                raise DebugError("no debug register left: three watchpoints is the most")
            return number, {"address": f"{address:#x}", "size": size}

        return await self._ask(lambda session: self._point(session, "watch", text, remove, insert))

    async def _point(self, session: Session, kind: str, text: str, remove: bool, insert) -> dict:
        known = session.points.get((kind, text))
        found: dict = {}
        if remove:
            if known is None:
                raise DebugError(f"there is no {kind} on {text}")
            await session.gdb.command(f"-break-delete {known}")
            del session.points[kind, text]
        elif known is None:
            session.points[kind, text], found = await insert(session)
        return {**found, "breakpoints": self._points(session)}

    @staticmethod
    def _points(session: Session) -> list[str]:
        return [f"{kind} {text}" for kind, text in session.points]

    # Describing a stop

    @staticmethod
    def _where(session: Session, thread: int | None, frame: int) -> str:
        return f"--thread {thread or session.gdb.thread} --frame {frame}"

    @staticmethod
    async def _value(session: Session, where: str, text: str) -> str:
        command = f"-data-evaluate-expression {where} {quote(text)}"
        return (await session.gdb.command(command))["value"]

    async def _describe(self, session: Session, thread: int | None = None, frame: int = 0) -> dict:
        gdb, where = session.gdb, self._where(session, thread, frame)
        only = f"--thread {thread or gdb.thread}"
        frames = (await gdb.command(f"-stack-list-frames {only} 0 {MAX_FRAMES - 1}"))["stack"]
        arguments = await gdb.command(
            f"-stack-list-arguments {only} --simple-values 0 {MAX_FRAMES - 1}"
        )
        variables = (await gdb.command(f"-stack-list-variables {where} --all-values"))["variables"]
        stack = []
        for one, given in zip(frames, arguments["stack-args"], strict=False):
            text = ", ".join(
                f"{arg['name']}={_cut(arg.get('value', '...'), 80)}" for arg in given["args"]
            )
            stack.append(f"#{one['level']} {_place(one)} ({text})")
        found = {
            "state": "stopped",
            "why": self._why(session),
            "thread": int(thread or gdb.thread),
            "stack": stack,
            "arguments": {v["name"]: _cut(v["value"]) for v in variables if "arg" in v},
            "locals": {v["name"]: _cut(v["value"]) for v in variables if "arg" not in v},
        }
        if "return-value" in gdb.stop:
            found["returned"] = _cut(gdb.stop["return-value"])
        return found

    @staticmethod
    def _why(session: Session) -> str:
        stop, fatal = session.gdb.stop, session.target.fatal
        if fatal:
            return (
                f"the app crashed with {fatal}. It can be inspected but not continued; "
                "debug_detach lets the normal crash report appear"
            )
        reason = stop.get("reason", "")
        named = {number: text for (_, text), number in session.points.items()}
        if reason == "breakpoint-hit":
            return f"breakpoint at {named.get(stop.get('bkptno'), '?')}"
        if reason == "watchpoint-trigger":
            old, new = (_cut(stop["value"].get(which, "?"), 80) for which in ("old", "new"))
            return f"{named.get(stop['wpt']['number'], '?')} changed from {old} to {new}"
        if reason == "signal-received" and stop.get("signal-name") not in (PAUSED, "0"):
            return (
                f"signal {stop['signal-name']}. It cannot be passed on: continuing drops it, "
                "and the app never sees it"
            )
        if reason in ("end-stepping-range", "function-finished"):
            return "step done"
        return f"paused near {session.stop_at}"
