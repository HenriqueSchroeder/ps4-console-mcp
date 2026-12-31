"""Bridge between gdb's remote protocol and ps4debug-NG.

gdb expects a target that stops when told and shows an instruction before running it. The
payload does neither, and this module covers the difference:

- There is no pause. A stop is asked for with a breakpoint on `pause_at`, a function the app
  runs often.
- On a breakpoint, the payload has already run the instruction there when it reports it. gdb is
  shown the state before it, and its next step on that thread is answered here, with the state
  the thread is really in. What that instruction wrote in memory is visible one step early.
- gdb removes and inserts every breakpoint at each stop. Doing the same on the console could
  move other threads, so only the differences are sent, when the app is about to run.
"""

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable, Collection
from pathlib import Path

from .ps4debug import (
    BREAKPOINTS,
    EXECUTE,
    HARDWARE_SLOTS,
    LENGTH_CODES,
    READABLE,
    WRITE,
    Client,
    DebugError,
    Event,
    Mapping,
    Regs,
    SessionLost,
)

log = logging.getLogger(__name__)

SIGINT, SIGTRAP = 2, 5
FATAL = {4: "SIGILL", 6: "SIGABRT", 8: "SIGFPE", 10: "SIGBUS", 11: "SIGSEGV"}
PACKET_SIZE = 0x4000
MAX_WATCHPOINTS = HARDWARE_SLOTS - 1  # one is kept for breakpoints on one-byte instructions
PAUSE_SLOT = BREAKPOINTS - 1

# gdb's numbering for x86-64: 17 registers of 8 bytes, 7 of 4, then the floating-point ones.
WIDE = "rax rbx rcx rdx rsi rdi rbp rsp r8 r9 r10 r11 r12 r13 r14 r15 rip".split()
NARROW = "eflags cs ss ds es fs gs".split()
# A function may leave anything in these, so they say nothing about the ones that called it.
SCRATCH = frozenset("rax rcx rdx rsi rdi r8 r9 r10 r11".split())
FLOATING = [10] * 8 + [4] * 8 + [16] * 16 + [4]

SYSCALL = b"\x0f\x05"
MAX_REFUSALS = 5  # gdb may insist for ever
STOP_TIMEOUT = 2.0  # for the last things to happen before letting go

PUSH_POP_NOP = {*range(0x50, 0x60), 0x90}
ONE_BYTE = PUSH_POP_NOP | {
    *range(0x91, 0x9A),
    *range(0x9B, 0xA0),
    *range(0xA4, 0xA8),
    *range(0xAA, 0xB0),
    *range(0x6C, 0x70),
    *range(0xEC, 0xF0),
    *range(0xF8, 0xFE),
    *(0xC3, 0xC9, 0xCB, 0xCC, 0xCF, 0xF1, 0xF4, 0xF5),
}

OK, FAILED, UNSUPPORTED = "OK", "E01", ""


class Ended(Exception):
    """gdb let go of the app, or the app is no longer there."""


class Target:
    """The debugged app. Only `pause` and `detach` make sense while it runs."""

    def __init__(self, client: Client, pid: int, pause_at: int):
        self.client, self.pid, self.pause_at = client, pid, pause_at
        self.running = True
        self.stopped_at = 0.0
        self.thread = 0
        self.signal = 0
        self.reason = ""  # as in gdb's stop reply: "swbreak:;", "watch:7f00;"
        self.fatal: str | None = None
        self.threads: list[int] = []
        # Asked for by gdb.
        self.breakpoints: set[int] = set()
        self.watchpoints: set[tuple[int, int]] = set()
        # In place on the console.
        self._software: dict[int, tuple[int, int]] = {}  # address: slot, original byte
        self._hardware: dict[int, tuple[int, int, int]] = {}  # slot: address, kind, size
        self._hardware_threads: set[int] = set()
        self._pausing: int | None = None
        self._stepping = False
        # An interrupt arrives at any time, also halfway through a stop or a resume.
        self._changing = asyncio.Lock()
        self._before: Regs | None = None  # of `thread`, before the instruction already run
        self._regs: dict[int, Regs] = {}
        self._maps: list[Mapping] | None = None
        self._watched: dict[tuple[int, int], bytes] = {}

    # Stops

    async def pause(self) -> None:
        """Asks for a stop; `wait` brings it, unless the app never gets to `pause_at`."""
        async with self._changing:
            if self.running and self._pausing is None:
                await self._start_pausing()

    async def _start_pausing(self) -> None:
        if self._stepping:  # and maybe blocked: the payload would drop the stop of any other
            await self.client.forget_step()
        address = self.pause_at
        for _ in range(16):
            if (byte := (await self._raw(address, 1))[0]) not in PUSH_POP_NOP:
                break
            address += 1  # nothing jumps between the pushes a function starts with
        if byte in ONE_BYTE:
            raise DebugError(f"cannot pause at {self.pause_at:#x}: pick a longer function")
        if address in self._software:
            self._pausing = address
            return
        await self.client.set_breakpoint(PAUSE_SLOT, address)
        self._software[address] = (PAUSE_SLOT, byte)
        self._pausing = address

    async def wait(self) -> None:
        event = await self.client.event()
        async with self._changing:
            await self._stopped(event)

    async def _stopped(self, event: Event) -> None:
        self.running = False
        self.stopped_at = time.monotonic()
        self.thread, self.signal = event.thread, event.signal
        self.fatal = FATAL.get(event.signal)
        self._regs.clear()
        self._maps = None
        self.threads = await self.client.threads()
        if self.thread not in self.threads:
            raise DebugError(f"the debugger reported a stop of unknown thread {self.thread}")
        real = await self.regs(self.thread)
        # Only what gdb sees: the payload leaves garbage in the others.
        moved = any(real[name] != event.regs[name] for name in WIDE + NARROW)
        self._before = event.regs if moved else None
        self.reason = await self._why(event.regs["rip"], event.dr6)
        if self._pausing is not None:
            step_ended = self._stepping and self.signal == SIGTRAP and not self.reason
            if self.reason == "pause" or step_ended:
                self.signal, self.reason = SIGINT, ""
            await self._stop_pausing()
        self._stepping = False

    async def _why(self, address: int, dr6: int) -> str:
        if self.signal != SIGTRAP:
            return ""
        if self._before:
            if address in self.breakpoints:
                return "swbreak:;"
            return "pause" if address == self._pausing else ""
        if self._stepping:  # DR6 may still have the bits of an earlier hit
            return await self._changed()
        hits = [
            f"watch:{watched:x};"
            for slot, (watched, kind, _) in self._hardware.items()
            if kind == WRITE and dr6 >> slot & 1
        ]
        if len(hits) > 1:
            return await self._changed() or hits[0]
        return hits[0] if hits else ""

    async def _changed(self) -> str:
        for (address, size), before in self._watched.items():
            if await self.read(address, size) != before:
                return f"watch:{address:x};"
        return ""

    async def _stop_pausing(self) -> None:
        address, self._pausing = self._pausing, None
        if self._software[address][0] == PAUSE_SLOT:
            await self.client.set_breakpoint(PAUSE_SLOT, None)
            del self._software[address]

    # Looking

    async def regs(self, thread: int) -> Regs:
        if self.running or thread not in self.threads:
            raise DebugError(f"no stopped thread {thread}")
        if thread not in self._regs:
            self._regs[thread] = await self.client.regs(thread)
        return self._regs[thread]

    async def shown_regs(self, thread: int) -> Regs:
        if thread == self.thread and self._before:
            return self._before
        regs = await self.regs(thread)
        if self._waiting(thread, regs):
            return {**regs, "rip": regs["rip"] - 1}
        return regs

    def _waiting(self, thread: int, regs: Regs) -> bool:
        """It hit a breakpoint too, and will be reported after the next resume. Until then it
        is one byte past it, in the middle of the real instruction."""
        return thread != self.thread and regs["rip"] - 1 in self._software

    async def read(self, address: int, size: int) -> bytes:
        """What is mapped from `address` on, at most `size` bytes, without our breakpoints."""
        if self.running:
            raise DebugError("the app is running")
        if self._maps is None:
            self._maps = sorted(await self.client.maps(self.pid), key=lambda m: m.start)
        end = address
        for mapping in self._maps:
            if mapping.start <= end < mapping.end and mapping.prot & READABLE:
                end = mapping.end
        end = min(end, address + size)
        if end <= address:
            raise DebugError(f"nothing is mapped at {address:#x}")
        return await self._raw(address, end - address)

    async def _raw(self, address: int, size: int) -> bytes:
        data = bytearray(await self.client.read(self.pid, address, size))
        for place, (_, byte) in self._software.items():
            if address <= place < address + size:
                data[place - address] = byte
        return bytes(data)

    # Breakpoints

    async def add_breakpoint(self, address: int) -> None:
        wanted = self.breakpoints | {address}
        await self._check_room(wanted, self.watchpoints)
        self.breakpoints = wanted

    async def add_watchpoint(self, address: int, size: int) -> None:
        if size not in LENGTH_CODES or address % size:
            raise DebugError("only aligned 1, 2, 4 or 8 bytes can be watched")
        await self.read(address, size)
        wanted = self.watchpoints | {(address, size)}
        await self._check_room(self.breakpoints, wanted)
        self.watchpoints = wanted

    async def _one_byte(self, address: int) -> bool:
        return (await self.read(address, 1))[0] in ONE_BYTE

    async def _check_room(self, breakpoints: set[int], watchpoints: set) -> None:
        hardware = [address for address in breakpoints if await self._one_byte(address)]
        if len(watchpoints) > MAX_WATCHPOINTS or len(hardware) + len(watchpoints) > HARDWARE_SLOTS:
            raise DebugError("no hardware breakpoint left")
        if len(breakpoints) - len(hardware) > PAUSE_SLOT:
            raise DebugError("too many breakpoints")

    async def _apply(self) -> None:
        """Makes the console match what gdb asked for."""
        hardware = {(address, WRITE, size) for address, size in self.watchpoints}
        software = set()
        for address in self.breakpoints:
            if await self._one_byte(address):
                hardware.add((address, EXECUTE, 1))
            else:
                software.add(address)

        for address in [a for a in self._software if a not in software]:
            await self.client.set_breakpoint(self._software[address][0], None)
            del self._software[address]
        for address in software - self._software.keys():
            used = {slot for slot, _ in self._software.values()}
            slot = next(slot for slot in range(BREAKPOINTS) if slot not in used)
            byte = (await self._raw(address, 1))[0]
            await self.client.set_breakpoint(slot, address)
            self._software[address] = (slot, byte)

        new_threads = set(self.threads) - self._hardware_threads
        for slot, placed in list(self._hardware.items()):
            if placed not in hardware or new_threads:
                await self.client.set_hardware(slot, None)
                del self._hardware[slot]
        for wanted in hardware - set(self._hardware.values()):
            slot = next(slot for slot in range(HARDWARE_SLOTS) if slot not in self._hardware)
            await self.client.set_hardware(slot, *wanted)
            self._hardware[slot] = wanted
        self._hardware_threads = set(self.threads)
        self._watched = {place: await self.read(*place) for place in self.watchpoints}

    # Running

    async def resume(self, step: int | None = None) -> None:
        """Runs the app, or one instruction of thread `step`; the others run meanwhile."""
        async with self._changing:
            await self._resume(step)

    async def _resume(self, step: int | None) -> None:
        if self.fatal:
            raise DebugError(f"{self.fatal} cannot be passed on to the app: only detach is left")
        if step is not None and step not in self.threads:
            raise DebugError(f"no thread {step}")
        if self.signal not in (0, SIGINT, SIGTRAP):
            log.warning("signal %d was not delivered to the app", self.signal)
        if step is not None and step == self.thread and self._before:
            # The payload hides a watched write made by the instruction it ran by itself.
            self._before, self.signal, self.reason = None, SIGTRAP, await self._changed()
            return
        if step is not None:
            await self._check_step(step)
        await self._apply()
        self._stepping = step is not None
        self._before = None
        # From here on it may be running, even if the answer never comes.
        self.running = True
        if step is None:
            await self.client.resume()
        else:
            await self.client.step(step)

    async def _check_step(self, thread: int) -> None:
        regs = await self.regs(thread)
        if self._waiting(thread, regs):
            raise DebugError("this thread is waiting for its own breakpoint to be reported")
        # The step would only end with the call, which may be never. One about to enter a call
        # is right on it; one waiting in it is just past it.
        inside = thread != self.thread and await self.read(regs["rip"] - 2, 2) == SYSCALL
        if inside or await self.read(regs["rip"], 2) == SYSCALL:
            raise DebugError("this thread is in a system call")

    async def detach(self) -> None:
        """Leaves the app running as if nothing had been there. The payload removes what is in
        place: it also rescues the threads that hit a breakpoint and were not reported yet."""
        if self.running and self._stepping:
            # Let go in the middle of a step, the app could die of the trap at its end.
            with contextlib.suppress(DebugError, TimeoutError):
                async with asyncio.timeout(STOP_TIMEOUT):
                    await self.pause()
                    await self.wait()
        await self.client.detach()

    async def exited(self) -> bool:
        """Whether a lost session means that the app ended."""
        try:
            client = await Client.connect(self.client.host, self.client.port)
        except DebugError:
            return False
        try:
            return self.pid not in [pid for _, pid in await client.processes()]
        except DebugError:
            return False
        finally:
            client.close()


def encode_regs(regs: Regs, hidden: Collection[str] = ()) -> str:
    wide = "".join(
        "x" * 16 if name in hidden else regs[name].to_bytes(8, "little").hex() for name in WIDE
    )
    narrow = "".join(regs[name].to_bytes(4, "little").hex() for name in NARROW)
    return wide + narrow + "".join("x" * (2 * size) for size in FLOATING)


def encode_reg(regs: Regs, number: int, hidden: Collection[str] = ()) -> str:
    names = WIDE + NARROW
    if number < len(names) and names[number] in hidden:
        return "x" * 16
    if number < len(names):
        return regs[names[number]].to_bytes(8 if number < len(WIDE) else 4, "little").hex()
    if number < len(names) + len(FLOATING):
        return "x" * (2 * FLOATING[number - len(names)])
    raise DebugError(f"no register {number}")


class GdbServer:
    """Serves one gdb over a private unix socket. The target has to be stopped already."""

    def __init__(self, target: Target):
        self.target = target
        self.ended = ""  # why the session is over
        self.released = False  # whether the console confirmed that the app is free
        self.refusal = ""  # why a resume did not happen
        self.refusals = 0  # in a row
        self.gave_up = False
        self.hidden: Collection[str] = ()  # registers that gdb is told are not available
        self.done = asyncio.Event()
        self._selected = 0
        self._server: asyncio.Server | None = None
        self._session: asyncio.Task | None = None
        self._commands: dict[str, Callable[[str], Awaitable[str]]] = {
            "?": self._stop_reply,
            "g": self._read_regs,
            "p": self._read_reg,
            "m": self._read_memory,
            "H": self._select,
            "T": self._is_alive,
            "Z": self._insert,
            "z": self._remove,
            "q": self._query,
            "D": self._detach,
            "k": self._detach,
        }

    async def start(self, path: Path) -> None:
        """`path` belongs in a directory only the user can enter."""
        self._selected = self.target.thread
        old = os.umask(0o177)
        try:
            self._server = await asyncio.start_unix_server(self._on_gdb, str(path))
        finally:
            os.umask(old)

    async def stop(self) -> None:
        """Lets the app go, whatever gdb was doing."""
        if self._server:
            self._server.close()
        if self._session:
            self._session.cancel()
            await asyncio.wait([self._session])
        await self._finish("detached")

    async def _finish(self, why: str) -> None:
        if self.ended:
            return
        self.ended = why
        try:
            if why == "detached":
                await self.target.detach()
            self.released = not why.startswith("connection lost")
        except DebugError as error:
            # The payload also lets the app go when the connection closes.
            log.warning("detach: %s", error)
        finally:
            self.target.client.close()
            self.done.set()

    async def _on_gdb(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._session or self.ended:
            writer.close()
            return
        self._session = asyncio.current_task()
        why = "detached"
        try:
            await _Link(reader, writer, self._answer, self._run, self.target.pause).serve()
        except SessionLost as error:
            why = "app exited" if await self.target.exited() else f"connection lost: {error}"
            if why == "app exited":
                writer.write(_packet("W00"))
                # Closed before gdb acknowledges it, gdb reports a broken connection instead.
                with contextlib.suppress(OSError, EOFError, TimeoutError):
                    async with asyncio.timeout(STOP_TIMEOUT):
                        while await reader.readexactly(1) != b"+":
                            pass
        except (Ended, OSError, EOFError):
            pass
        except Exception:
            log.exception("gdb bridge")
        finally:
            await self._finish(why)
            writer.close()

    async def _answer(self, packet: str) -> str:
        if packet.startswith("v"):
            return "vCont;c;C;s;S" if packet == "vCont?" else UNSUPPORTED
        if packet[:1] in ("G", "P", "M", "X"):
            return FAILED  # looking only: nothing on the console is changed
        if not (command := self._commands.get(packet[:1])):
            return UNSUPPORTED
        try:
            return await command(packet[1:])
        except SessionLost:
            raise
        except (DebugError, ValueError, OverflowError) as error:
            log.info("gdb packet %.60r: %s", packet, error)
            return FAILED

    async def _run(self, actions: str) -> str:
        """vCont. Returns the reply when the app stops again."""
        step = None
        for action in actions.split(";"):
            verb, _, thread = action.partition(":")
            if verb[:1] in ("s", "S"):
                step = self._thread(thread) if thread else self._selected
                break
            if verb[:1] not in ("c", "C"):
                return FAILED
        try:
            await self.target.resume(step)
        except SessionLost:
            raise
        except DebugError as error:
            if self.target.running:
                raise SessionLost(str(error)) from None
            log.info("resume: %s", error)
            self.refusal = str(error)
            self.refusals += 1
            if self.refusals == MAX_REFUSALS:
                self.gave_up = True
                raise Ended from None
            return FAILED
        self.refusals = 0
        if self.target.running:
            await self.target.wait()
        self._selected = self.target.thread
        return await self._stop_reply("")

    async def _stop_reply(self, _: str) -> str:
        target = self.target
        return f"T{target.signal:02x}{target.reason}thread:{target.thread:x};"

    def _thread(self, text: str) -> int:
        number = int(text, 16)
        return number if number > 0 else self.target.thread

    async def _read_regs(self, _: str) -> str:
        return encode_regs(await self.target.shown_regs(self._selected), self.hidden)

    async def _read_reg(self, args: str) -> str:
        regs = await self.target.shown_regs(self._selected)
        return encode_reg(regs, int(args, 16), self.hidden)

    async def _read_memory(self, args: str) -> str:
        address, size = (int(part, 16) for part in args.split(","))
        return (await self.target.read(address, min(size, PACKET_SIZE // 2 - 8))).hex()

    async def _select(self, args: str) -> str:
        if args[:1] == "g":
            thread = self._thread(args[1:])
            if thread not in self.target.threads:
                return FAILED
            self._selected = thread
        return OK

    async def _is_alive(self, args: str) -> str:
        return OK if self._thread(args) in self.target.threads else FAILED

    async def _insert(self, args: str) -> str:
        kind, address, size = (int(part, 16) for part in args.split(";")[0].split(","))
        if kind in (0, 1):
            await self.target.add_breakpoint(address)
        elif kind == 2:
            await self.target.add_watchpoint(address, size)
        else:
            return UNSUPPORTED
        return OK

    async def _remove(self, args: str) -> str:
        kind, address, size = (int(part, 16) for part in args.split(","))
        if kind in (0, 1):
            self.target.breakpoints.discard(address)
        elif kind == 2:
            self.target.watchpoints.discard((address, size))
        else:
            return UNSUPPORTED
        return OK

    async def _query(self, args: str) -> str:
        if args.startswith("Supported"):
            return f"PacketSize={PACKET_SIZE:x};swbreak+;vContSupported+"
        if args == "Attached":
            return "1"
        if args == "C":
            return f"QC{self.target.thread:x}"
        if args == "fThreadInfo":
            return "m" + ",".join(f"{thread:x}" for thread in self.target.threads)
        if args == "sThreadInfo":
            return "l"
        if args.startswith("ThreadExtraInfo,"):
            thread = int(args.partition(",")[2], 16)
            if thread not in self.target.threads:
                return FAILED
            return (await self.target.client.thread_name(thread)).encode().hex()
        return UNSUPPORTED

    async def _detach(self, _: str) -> str:
        """Kill is a detach too: closing gdb must not close the app."""
        await self._finish("detached")
        return OK


def _packet(text: str) -> bytes:
    return f"${text}#{sum(text.encode()) & 0xFF:02x}".encode()


class _Link:
    """gdb's framing: `$packet#checksum`, acknowledged with + or -, and a bare 0x03 to stop."""

    def __init__(self, reader, writer, answer, run, pause):
        self.reader, self.writer = reader, writer
        self.answer, self.run, self.pause = answer, run, pause

    async def serve(self) -> None:
        while True:
            packet = await self._next()
            if packet is None:  # an interrupt with the app already stopped
                continue
            if packet.startswith("vCont;"):
                reply = await self._while_running(packet[6:])
            else:
                reply = await self.answer(packet)
            self.writer.write(_packet(reply))
            await self.writer.drain()
            if packet[:1] in ("D", "k"):
                raise Ended

    async def _while_running(self, actions: str) -> str:
        """The only thing gdb may send before the stop is an interrupt."""
        run = asyncio.ensure_future(self.run(actions))
        try:
            while True:
                heard = asyncio.ensure_future(self.reader.read(1))
                try:
                    await asyncio.wait({run, heard}, return_when=asyncio.FIRST_COMPLETED)
                    if run.done():
                        return run.result()
                    if not (byte := heard.result()):
                        raise EOFError
                finally:
                    if not heard.done():
                        heard.cancel()
                        await asyncio.wait([heard])
                if byte == b"\x03":
                    try:
                        await self.pause()
                    except SessionLost:
                        raise
                    except DebugError as error:
                        log.warning("pause: %s", error)
        finally:
            if not run.done():
                run.cancel()
                await asyncio.wait([run])

    async def _next(self) -> str | None:
        while (byte := await self.reader.readexactly(1)) != b"$":
            if byte == b"\x03":
                return None
        body = (await self.reader.readuntil(b"#"))[:-1]
        checksum = await self.reader.readexactly(2)
        if f"{sum(body) & 0xFF:02x}".encode() != checksum.lower():
            self.writer.write(b"-")
            return await self._next()
        self.writer.write(b"+")
        return body.decode("latin1")
