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
from .gdbstub import SCRATCH, GdbServer, Target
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
NOT_RESUMED = "0"  # the signal gdb makes up when the bridge refuses
GDB_SILENT = 3.0
SAME_SIZE = {1: "signed char", 2: "short", 4: "int", 8: "long"}
INNER = re.compile(r"\{([^{}]*)\}\s*([^;{}\s][^;{}]*)?;")
BASES = re.compile(r"(?<!:):(?!:)")
MEMBER = re.compile(r"(\w+)(?:\[[0-9]+\])*( : [0-9]+)?;")
FIELD = re.compile(r"(.+)(?:\.|->)\s*(\w+)")
FILE_LINE = re.compile(r"([^:]+):([0-9]{1,7})")
STEPS = {"into": "-exec-step", "over": "-exec-next", "out": "-exec-finish"}
NO_SESSION = "nothing is being debugged: call debug_attach"
UNAVAILABLE = "<unavailable>"
NOT_READ = "it may be in a floating-point register, and those cannot be read"
REFERENCE = re.compile(r"@0x[0-9a-f]+")
FLOATING = re.compile(r"\b(float|double|_Complex|_Float\w+|__m\d+\w*|vector_size)\b")
COMMENT = re.compile(r"/\*.*?\*/", re.S)
WHOLE = re.compile(
    r"\s*(const |volatile )*(unsigned|signed|char|short|int|long|bool|_Bool|u?int\d+_t|s?size_t)\b"
)
LOST_IN_CALL = (
    "not available in this frame: it was in a register that the called function may have reused. "
    'debug_step("out") until this frame is #0 may bring it back'
)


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
            for wanted in (b".text", b".debug_line"):
                if content.startswith(wanted + b"\0", headers[names][4] + name):
                    found[wanted] = address, offset, length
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


def read_class(text: str) -> tuple[dict[str, bool], list[str]]:
    """Fields, with whether each is a bit-field, and base classes, from what gdb's ptype shows."""
    head, _, body = text.partition("{")
    while inner := INNER.search(body):  # the fields of one without a name belong to the outer
        kept = "" if inner[2] else inner[1]
        body = body[: inner.start()] + kept + body[inner.end() :]
    bases, depth = [""], 0
    for char in "".join(BASES.split(head, maxsplit=1)[1:]):
        depth += (char == "<") - (char == ">")
        if char == "," and not depth:
            bases.append("")
        else:
            bases[-1] += char
    names = [
        re.sub(r"\b(?:virtual|public|protected|private)\b", "", base).strip() for base in bases
    ]
    fields = {name: bool(bits) for name, bits in MEMBER.findall(body)}
    return fields, [name for name in names if name]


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
    # (kind, text): gdb's number, and the address for a watch
    points: dict[tuple[str, str], tuple[str, int]] = field(default_factory=dict)
    why: str = ""  # we ended it
    last_use: float = field(default_factory=time.monotonic)
    resumed_at: float = 0.0
    closing: asyncio.Task | None = None

    @property
    def stopped(self) -> bool:
        return self.gdb.stopped.is_set()

    def running(self) -> dict:
        since = max(self.target.stopped_at, self.resumed_at)
        if not self.target.running and time.monotonic() - since > GDB_SILENT:
            raise DebugError("the app stopped but gdb does not answer: debug_detach")
        return {"state": "running"}


class Debugger:
    def __init__(self, host: str, port: int = PORT, event_port: int = EVENT_PORT):
        self.host, self.port, self.event_port = host, port, event_port
        # Held while gdb is asked something, not while the app runs: another call may pause it.
        self.lock = asyncio.Lock()
        self.session: Session | None = None
        self.ended = ""  # how the last session finished
        self._attaching: asyncio.Task | None = None
        self._leaving = False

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
            if self._leaving:
                raise DebugError("the daemon is stopping")
            self._attaching = asyncio.ensure_future(self._attach(elf, stop_at, place, timeout))
            try:
                await self._attaching
                return await self._describe(self.session)
            except BaseException:  # nobody would know that the app is stopped
                await self._whole(self._detach("it could not be started"))
                raise
            finally:
                self._attaching = None

    async def _attach(self, elf, stop_at: str, place: str, timeout: float) -> None:
        copy = config.cache_dir() / "debugged.elf"
        gdb = client = target = None
        recorded, free = False, True
        try:
            if problem := await self._recover():
                raise DebugError(
                    "the last session was cut and its app may still be frozen: it is let go as "
                    f"soon as the console answers. For now: {problem}"
                )
            program = await asyncio.to_thread(copy_program, elf, copy)
            client = await Client.connect(self.host, self.port)
            pid, base = await self._find(client, program)
            gdb = await Gdb.start()
            await gdb.console(f"symbol-file -o {base - program.start:#x} {quote(str(copy))}")
            pause_at = await self._address(gdb, place, stop_at)
            self._remember(pid)
            recorded, free = True, False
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
            if recorded and free:
                self._forget()
            raise
        self.ended = ""
        self.session = session = Session(str(elf), stop_at, target, server, gdb)
        session.closing = asyncio.create_task(self._close(session, copy))
        log.info("debugging process %d", pid)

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
            raise DebugError(
                f"{name} is in more than one place: give its full signature, like "
                "ns::draw(int), or a line that is only in one"
            )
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
        why = server.ended
        if why == "detached":
            why = session.why or "gdb ended, so the app was let go"
            if server.gave_up and not session.why:
                why = f"the app could not go on ({server.refusal}), so it was let go"
        elif server.released:
            why = "the app ended"
        if not server.released:
            why += (
                ". The console did not confirm it: if the app is frozen, it is let go as soon as "
            )
            why += "the console answers"
        try:
            await session.gdb.close()
            if server.released:
                self._forget()
            await asyncio.to_thread(copy.unlink, missing_ok=True)
        except OSError as error:
            log.warning("cleaning up: %s", error)
        finally:
            self.ended, self.session = why, None
            log.info("debugging over: %s", why)

    # The app is not left behind

    def _remember(self, pid: int) -> None:
        path = config.debug_session_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": pid}))

    def _forget(self) -> None:
        config.debug_session_path().unlink(missing_ok=True)

    async def _recover(self) -> str:
        """Lets go of an app that a lost session may have left stopped. Returns what is in the way,
        if it has to be tried again."""
        try:
            pid = int(json.loads(config.debug_session_path().read_text())["pid"])
        except FileNotFoundError:
            return ""
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            self._forget()
            return ""
        try:
            client = await Client.connect(self.host, self.port)
        except NotLoaded:  # the console restarted, and the app with it
            self._forget()
            return ""
        except DebugError as error:
            log.info("the last session is still to be closed: %s", error)
            return str(error)
        try:
            if pid in [number for _, number in await client.processes()]:
                await client.detach()
                log.info("closed the last session")
        except SessionLost as error:
            return str(error)
        except DebugError:
            pass  # refused: nothing is attached
        finally:
            client.close()
        self._forget()
        return ""

    async def run(self, stopping: asyncio.Event) -> None:
        self._recover_at = 0.0
        try:
            while not stopping.is_set():
                try:
                    await self._look_after()
                except Exception:  # whatever it is, the next look has to happen
                    log.exception("debugger")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stopping.wait(), min(1, IDLE_STOPPED / 4))
        finally:
            self._leaving = True
            if self._attaching:
                self._attaching.cancel()
            await self.detach("the daemon stopped")

    async def _look_after(self) -> None:
        now = time.monotonic()
        if not self.active:
            if now >= self._recover_at and config.debug_session_path().exists():
                self._recover_at = now + RECOVER_EVERY
                async with self.lock:
                    if not self.session:
                        await self._recover()
        elif self._forgotten(now):
            await self.detach(
                f"the app was stopped for {IDLE_STOPPED:.0f} s without a debug call, so it "
                "was let go"
            )

    def _forgotten(self, now: float) -> bool:
        """Asks the bridge, not gdb, which may be the one that hangs."""
        session = self.session
        if not session or session.target.running or self.lock.locked():
            return False
        return now - max(session.last_use, session.target.stopped_at) > IDLE_STOPPED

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
                return await self._whole(self._sound(session, work(session)))
            finally:
                session.last_use = time.monotonic()

    async def _sound(self, session: Session, work):
        """When the session breaks under a command, says that and not what gdb made of it."""
        try:
            return await work
        except DebugError:
            if not (session.server.ended or session.target.client.lost):
                raise
        await asyncio.wait({session.closing}, timeout=GDB_SILENT)
        raise DebugError(f"the session is over: {self.ended or 'the connection was lost'}")

    async def go(self, command: str, timeout: float) -> dict:
        async with self.lock:
            session = self._stopped()
            if session.target.fatal:
                raise DebugError(
                    f"the app crashed with {session.target.fatal} and cannot go on: look around, "
                    "then debug_detach"
                )
            await self._whole(self._sound(session, self._hide_scratch(session, False)))
            session.server.refusals = 0
            session.resumed_at = time.monotonic()
            await self._whole(self._sound(session, session.gdb.run(command)))
        result = await self._until_stop(session, timeout)
        if result["state"] == "stopped" and (error := self._refused(session)):
            raise DebugError(error)
        return result

    @staticmethod
    def _refused(session: Session) -> str:
        """Why the app is where it was, if the last thing it was asked was to move."""
        stop = session.gdb.stop
        if stop.get("signal-name") == NOT_RESUMED:
            return session.server.refusal
        error = stop.get("error", "")
        for (kind, text), (number, _) in session.points.items():
            if re.search(rf"(break|watch)point {number}\b", error):
                error += f" ({kind} {text}: remove it to go on)"
        return error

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
                return session.running()
            return await self._whole(self._sound(session, self._describe(session)))

    async def state(self, thread: int | None, frame: int) -> dict:
        async with self.lock:
            session = self._current()
            if not session.stopped:
                return {**session.running(), "breakpoints": self._points(session)}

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
            where = await self._look_at(session, thread, frame)
            value = await self._value(session, where, text)
            if REFERENCE.fullmatch(value):  # only says where it points
                with contextlib.suppress(DebugError):
                    value += f": {await self._value(session, where, f'*&({text})')}"
            return {"value": _cut(value, MAX_PRINT)}

        return await self._ask(look)

    # Breakpoints and watchpoints

    async def break_at(self, place: object, remove: bool) -> dict:
        options = location(place)
        text = place.strip()

        async def insert(session: Session) -> dict:
            if ("break", text) in session.points:
                return {}
            found = (await session.gdb.command(f"-break-insert {options}"))["bkpt"]
            session.points["break", text] = found["number"], 0
            return {"at": [_place(one) for one in found.get("locations") or [found]]}

        return await self._ask(lambda session: self._point(session, "break", text, remove, insert))

    async def watch(self, expression: object, thread, frame: int, remove: bool) -> dict:
        text = check_expression(expression)

        async def insert(session: Session) -> dict:
            # The address is watched, not the expression: gdb would follow every pointer in it
            # with one more register, and check a variable of a function at each return.
            where = await self._look_at(session, thread, frame)
            value = await self._value(session, where, f"*&({text})")
            address = int(await self._value(session, where, f"(unsigned long)&({text})"))
            size = int(await self._value(session, where, f"sizeof({text})"))
            if size not in SAME_SIZE or address % size:
                raise DebugError(
                    f"{text} has {size} bytes at {address:#x}, and only aligned 1, 2, 4 or 8 can "
                    "be watched: pick one field"
                )
            if await self._is_bit_field(session, where, text):
                raise DebugError(f"{text} is a bit-field, and shares its bytes with others")
            old, before = session.points.get(("watch", text), ("", None))
            if address != before:
                if old:  # first, as there may be no register for both
                    await session.gdb.command(f"-break-delete {old}")
                    del session.points["watch", text]
                number = await self._insert_watch(session, where, text, address, size)
                session.points["watch", text] = number, address
            return {"address": f"{address:#x}", "size": size, "value": _cut(value)}

        return await self._ask(lambda session: self._point(session, "watch", text, remove, insert))

    async def _is_bit_field(self, session: Session, where: str, text: str) -> bool:
        """gdb gives an address even to these: the one of the whole word."""
        plain = await self._value(session, where, text)
        # A reference shows its address too, so it never looks the same.
        if plain[:1] not in "(@" and plain != await self._value(session, where, f"*&({text})"):
            return True
        while text.startswith("(") and text.endswith(")"):
            text = text[1:-1].strip()
        with contextlib.suppress(DebugError):
            if match := FIELD.fullmatch(text):
                return await self._has_bit_field(session, where, match[1], match[2])
            if text.isidentifier():  # inside a method
                if await self._value(session, where, f"&({text}) == &(this->{text})") == "true":
                    return await self._has_bit_field(session, where, "*this", text)
        return False

    async def _has_bit_field(self, session: Session, where: str, owner: str, name: str) -> bool:
        """`owner`, a value or a type, or the nearest of the classes it comes from."""
        fields, bases = read_class(await session.gdb.console(f"ptype {owner}", where))
        if name in fields:
            return fields[name]
        for base in bases:
            with contextlib.suppress(DebugError):  # one that cannot be named
                # Said to be a type, as a variable may have the same name.
                if await self._has_bit_field(session, where, f"struct {base}", name):
                    return True
        return False

    async def _insert_watch(
        self, session: Session, where: str, text: str, address: int, size: int
    ) -> str:
        gdb = session.gdb
        # Through its address, a reference has the type of what it refers to.
        variable = await gdb.command(f"-var-create {where} - * {quote(f'*&({text})')}")
        await gdb.command(f"-var-delete {variable['name']}")
        try:
            found = await gdb.command(self._watch_command(variable["type"], address))
        except DebugError:  # a type that has no name to call it by
            found = await gdb.command(self._watch_command(SAME_SIZE[size], address))
        number = found["wpt"]["number"]
        table = (await gdb.command(f"-break-info {number}"))["BreakpointTable"]["body"]
        if [row["type"] for row in table] != ["hw watchpoint"]:
            # It would run the app one instruction at a time.
            await gdb.command(f"-break-delete {number}")
            raise DebugError("no debug register left: three watchpoints is the most")
        return number

    @staticmethod
    def _watch_command(kind: str, address: int) -> str:
        return f"-break-watch {quote(f'{{{kind}}} {address:#x}')}"

    async def _point(self, session: Session, kind: str, text: str, remove: bool, insert) -> dict:
        found: dict = {}
        if not remove:
            found = await insert(session)
        elif known := session.points.get((kind, text)):
            await session.gdb.command(f"-break-delete {known[0]}")
            del session.points[kind, text]
        else:
            raise DebugError(f"there is no {kind} on {text}")
        return {**found, "breakpoints": self._points(session)}

    @staticmethod
    def _points(session: Session) -> list[str]:
        return [f"{kind} {text}" for kind, text in session.points]

    # Describing a stop

    @staticmethod
    def _where(session: Session, thread: int | None, frame: int) -> str:
        return f"--thread {thread or session.gdb.thread} --frame {frame}"

    async def _look_at(self, session: Session, thread: int | None, frame: int) -> str:
        """`_where`, with the registers that are true there. Compilers may say that a variable is
        in a scratch register during a call, and gdb would show what the called function left."""
        outer = frame > 0 and frame >= await self._innermost(session, thread, frame)
        await self._hide_scratch(session, outer)
        return self._where(session, thread, frame)

    async def _innermost(self, session: Session, thread: int | None, limit: int) -> int:
        """How many frames, up to `limit`, belong to the function that is running: the first and
        those it was inlined into, which share its registers."""
        await self._hide_scratch(session, False)  # some prologues need them to find the caller
        for frame in range(limit + 1):
            where = self._where(session, thread, frame)
            try:
                about = await session.gdb.console("info frame", where)
            except DebugError:  # a broken stack, as after some crashes
                return frame + 1
            if "inlined into frame" not in about:
                return frame + 1
        return limit + 1

    @staticmethod
    async def _hide_scratch(session: Session, hide: bool) -> None:
        hidden = SCRATCH if hide else ()
        if session.server.hidden != hidden:
            session.server.hidden = hidden
            await session.gdb.console("maintenance flush register-cache")

    @staticmethod
    async def _value(session: Session, where: str, text: str) -> str:
        command = f"-data-evaluate-expression {where} {quote(text)}"
        try:
            value = (await session.gdb.command(command))["value"]
        except DebugError as error:
            if str(error) != "value is not available":
                raise
            value = UNAVAILABLE
        if value == UNAVAILABLE:
            raise DebugError(LOST_IN_CALL if session.server.hidden else NOT_READ)
        return value

    async def _describe(self, session: Session, thread: int | None = None, frame: int = 0) -> dict:
        gdb = session.gdb
        await self._hide_scratch(session, False)
        only = f"--thread {thread or gdb.thread}"
        frames = (await gdb.command(f"-stack-list-frames {only} 0 {MAX_FRAMES - 1}"))["stack"]
        innermost = await self._innermost(session, thread, len(frames) - 1)
        arguments = []
        for hide, first, last in (
            (False, 0, innermost - 1),
            (True, innermost, len(frames) - 1),
        ):
            if first <= last:
                await self._hide_scratch(session, hide)
                command = f"-stack-list-arguments {only} --simple-values {first} {last}"
                try:
                    arguments += (await gdb.command(command))["stack-args"]
                except DebugError:  # the way to the callers was in one of the hidden registers
                    arguments += [{"args": [{"name": "?"}]}] * (last - first + 1)
        where = await self._look_at(session, thread, frame)
        variables = (await gdb.command(f"-stack-list-variables {where} --all-values"))["variables"]
        stack = []
        for one, given in zip(frames, arguments, strict=False):
            text = ", ".join(
                f"{arg['name']}={_cut(arg.get('value', '...'), 80)}" for arg in given["args"]
            )
            stack.append(f"#{one['level']} {_place(one)} ({text})")
        found = {
            "state": "stopped",
            "why": self._why(session),
            "thread": int(thread or gdb.thread),
            "stack": stack,
            "arguments": {},
            "locals": {},
        }
        for one in variables:  # the innermost first, which is the one the code sees
            group = found["arguments" if "arg" in one else "locals"]
            group.setdefault(one["name"], _cut(one["value"]))
        if "return-value" in gdb.stop:
            read = await self._is_read(gdb, gdb.stop["gdb-result-var"])
            found["returned"] = _cut(gdb.stop["return-value"]) if read else f"unknown: {NOT_READ}"
        return found

    @staticmethod
    async def _is_read(gdb: Gdb, result: str) -> bool:
        """Whether a returned value came in registers that are read: gdb takes others as zero."""
        try:
            kind = COMMENT.sub("", await gdb.console(f"ptype/omt {result}")).removeprefix("type = ")
            size = (await gdb.command(f'-data-evaluate-expression "sizeof({result})"'))["value"]
        except DebugError:
            return False
        if "{" not in kind:
            pointer = kind.rstrip().endswith(("*", "&")) or "(*" in kind
            return pointer or not FLOATING.search(kind)
        if kind.startswith("enum") or int(size) > 16:  # the big ones come through memory
            return True
        fields = [one for one in kind.splitlines() if one.rstrip().endswith(";")]
        if BASES.search(kind.split("{")[0]) or not fields:  # what it inherits is not listed
            return False
        return all("*" in one or "&" in one or WHOLE.match(one) for one in fields)

    @staticmethod
    def _why(session: Session) -> str:
        stop, fatal = session.gdb.stop, session.target.fatal
        if fatal:
            return (
                f"the app crashed with {fatal}. It can be inspected but not continued; "
                "debug_detach lets the normal crash report appear"
            )
        reason = stop.get("reason", "")
        named = {number: text for (_, text), (number, _) in session.points.items()}
        if refused := Debugger._refused(session):
            return f"it could not go on: {refused}"
        if reason == "breakpoint-hit":
            return f"breakpoint at {named.get(stop.get('bkptno'), '?')}"
        if reason == "watchpoint-trigger":
            old, new = (_cut(stop["value"].get(which, "?"), 80) for which in ("old", "new"))
            return f"{named.get(stop['wpt']['number'], '?')} changed from {old} to {new}"
        if reason == "signal-received" and stop.get("signal-name") != PAUSED:
            return (
                f"signal {stop['signal-name']}. It cannot be passed on: continuing drops it, "
                "and the app never sees it"
            )
        if reason in ("end-stepping-range", "function-finished"):
            return "step done"
        return f"paused near {session.stop_at}"
