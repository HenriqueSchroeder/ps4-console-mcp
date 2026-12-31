"""ps4debug-NG 1.3.5 over a real Linux process.

It speaks the same protocol on top of ptrace and keeps what is awkward in the original: the
instruction under a breakpoint has already run when it is reported, handlers that fail hang up,
unmapped memory reads as zeros, `trapno` and `err` are garbage, the events of other threads are
lost during a step, and there is no pause. Checked against the source of the payload, not against
its documentation, and against the console.
"""

import contextlib
import ctypes
import os
import select
import signal
import socket
import struct
import subprocess
import threading
import time

libc = ctypes.CDLL(None, use_errno=True)
libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
libc.ptrace.restype = ctypes.c_long

CONT, STEP, DETACH, SEIZE, INTERRUPT = 7, 9, 17, 0x4206, 0x4207
PEEKUSER, POKEUSER, GETREGS, SETREGS = 3, 6, 12, 13
TRACE_CLONE, CLONED, EVENT_STOP, WALL = 8, 3, 128, 0x40000000
DEBUG_REGS = 848  # offsetof(struct user, u_debugreg)
LINUX = (
    "r15 r14 r13 r12 rbp rbx r11 r10 r9 r8 rax rcx rdx rsi rdi orig_rax rip cs eflags rsp ss "
    "fs_base gs_base ds es fs gs"
).split()
WIDE = "r15 r14 r13 r12 r11 r10 r9 r8 rdi rsi rbp rbx rdx rcx rax".split()
SUCCESS, ERROR, ALREADY = 0x80000000, 0xF0000001, 0xF0000004
BRAND = b"ps4debug-NG by Pharaoh2k v1.3.5\x001.2"
MASK = (1 << 64) - 1
FREEBSD_SIGNALS = {
    signal.SIGURG: 16,
    signal.SIGUSR1: 30,
    signal.SIGUSR2: 31,
    signal.SIGBUS: 10,
    signal.SIGSYS: 12,
}


def ptrace(request, thread, address=0, data=0):
    ctypes.set_errno(0)
    result = libc.ptrace(request, thread, address, data)
    if result == -1 and (code := ctypes.get_errno()):
        raise OSError(code, os.strerror(code))
    return result


class HangUp(Exception):
    pass


class FakePs4Debug:
    def __init__(self, command: list[str]):
        self.command = command
        self.brand = BRAND
        self.connect_back = True
        self.intruder = False
        self.connect_back_refused = False
        self.asleep = False  # a stepped thread that is blocked in a system call
        self.sticky_dr6 = 0  # what is left of earlier hits: the processor does not clear them
        self.log: list[tuple] = []  # commands that change something, in order
        self.stepping = 0
        self.debugging = False
        self.port = self.pid = 0
        self._closing = False
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._main, daemon=True)

    def start(self) -> "FakePs4Debug":
        self._thread.start()
        assert self._ready.wait(5)
        return self

    def stop(self) -> None:
        self._closing = True
        self._thread.join(10)
        assert not self._thread.is_alive()

    # ptrace only obeys the thread that attached, so everything happens in this one.
    def _main(self) -> None:
        app = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        self.poll = app.poll
        self.stdin = app.stdin
        self.pid = app.pid
        listener = socket.create_server(("127.0.0.1", 0))
        self.port = listener.getsockname()[1]
        self.clients: list[socket.socket] = []
        self.owner = self.events = None
        self.stopped = False
        self.gone = False
        self._reset()
        self._ready.set()
        try:
            while not self._closing:
                readable, _, _ = select.select([listener, *self.clients], [], [], 0.0005)
                for ready in readable:
                    if ready is listener:
                        self.clients.append(listener.accept()[0])
                        continue
                    try:
                        self._serve(ready)
                    except (HangUp, OSError):
                        self._hang_up(ready)
                if self.debugging:
                    self._dispatch()
        finally:
            for client in list(self.clients):
                self._hang_up(client)
            listener.close()
            app.stdin.close()
            with contextlib.suppress(OSError):
                os.kill(self.pid, signal.SIGKILL)
            if not self.gone:
                with contextlib.suppress(ChildProcessError):
                    os.waitpid(self.pid, 0)

    def _reset(self) -> None:
        self.pending: list[tuple[int, int]] = []
        self.breakpoints: dict[int, tuple[int, bytes]] = {}
        self.debug_regs = [0] * 8
        self.at_stop: set[int] = set()
        self.passing: dict[int, int] = {}

    def _hang_up(self, client: socket.socket) -> None:
        if client in self.clients:
            self.clients.remove(client)
        client.close()
        if client is self.owner:
            self._teardown()

    # Threads. FreeBSD stops the whole process on an event; here it is done by hand.

    def threads(self) -> list[int]:
        try:
            return sorted((int(t) for t in os.listdir(f"/proc/{self.pid}/task")), reverse=True)
        except FileNotFoundError:
            return []

    def _wait(self) -> tuple[int, int] | None:
        """The next stop that means something, as (thread, signal)."""
        # Thread by thread: waiting for any child would steal those of the test itself.
        for thread in {*self.threads(), self.pid} - self.at_stop:
            try:
                found, status = os.waitpid(thread, WALL | os.WNOHANG)
            except ChildProcessError:
                self.gone = self.gone or thread == self.pid
                continue
            if not found:
                continue
            if not os.WIFSTOPPED(status):
                self.gone = self.gone or thread == self.pid
                continue
            self.at_stop.add(thread)
            if status >> 16 not in (EVENT_STOP, CLONED):
                return thread, os.WSTOPSIG(status)
            if not self.stopped:
                self._run(thread)
        return None

    def _run(self, thread: int, request: int = CONT) -> None:
        self.at_stop.discard(thread)
        with contextlib.suppress(ProcessLookupError):
            ptrace(request, thread, 0, self.passing.pop(thread, 0))

    def _stop_all(self) -> list[tuple[int, int]]:
        """Returns the events of other threads that arrived meanwhile."""
        self.stopped = True
        events = []
        while waiting := [t for t in self.threads() if t not in self.at_stop]:
            for thread in waiting:
                with contextlib.suppress(OSError):
                    ptrace(INTERRUPT, thread)
            time.sleep(0.0002)
            while event := self._wait():
                events.append(event)
            if self.gone:
                break
        return events

    def _run_all(self, step: int = 0) -> None:
        """A thread with an event still to be reported does not run before that."""
        self.stopped = False
        for thread in self.at_stop - dict(self.pending).keys():
            if not (self.asleep and thread == step):
                self._run(thread, STEP if thread == step else CONT)

    @contextlib.contextmanager
    def _briefly_stopped(self):
        """Requests on a running process work on the console too."""
        if self.stopped:
            yield
            return
        self.pending += self._stop_all()
        yield
        self._run_all()

    def _regs(self, thread: int) -> dict[str, int]:
        raw = (ctypes.c_ulonglong * len(LINUX))()
        ptrace(GETREGS, thread, 0, ctypes.addressof(raw))
        return dict(zip(LINUX, raw, strict=True))

    def _set_regs(self, thread: int, regs: dict[str, int]) -> None:
        raw = (ctypes.c_ulonglong * len(LINUX))(*(regs[name] for name in LINUX))
        ptrace(SETREGS, thread, 0, ctypes.addressof(raw))

    def _memory(self, address: int, size: int = 0, data: bytes = b"") -> bytes:
        try:
            with open(f"/proc/{self.pid}/mem", "r+b" if data else "rb", buffering=0) as memory:
                memory.seek(address)
                return memory.write(data) and b"" if data else memory.read(size)
        except (OSError, ValueError, OverflowError):
            return b""

    def _write_debug_regs(self, thread: int, values: list[int]) -> None:
        ptrace(POKEUSER, thread, DEBUG_REGS + 7 * 8, 0)
        for index in (0, 1, 2, 3, 7):
            ptrace(POKEUSER, thread, DEBUG_REGS + index * 8, values[index])

    # Events

    def _step_alone(self, thread: int) -> None:
        self._run(thread, STEP)
        while thread not in self.at_stop and not self.gone:
            _, status = os.waitpid(thread, WALL)
            self.at_stop.add(thread)
            if status >> 16 == EVENT_STOP:  # left from stopping it before: nothing ran
                self._run(thread, STEP)

    def _dispatch(self) -> None:
        if self.gone:
            self._hang_up(self.owner)
            return
        if self.stopped:
            return
        event = self.pending.pop(0) if self.pending else self._wait()
        if self.gone:
            self._hang_up(self.owner)
        if not event:
            return
        thread, number = event
        self.pending += self._stop_all()
        if number == signal.SIGSTOP:
            return
        regs = self._regs(thread)
        shown = dict(regs)
        self.sticky_dr6 |= ptrace(PEEKUSER, thread, DEBUG_REGS + 6 * 8) & MASK
        dr6 = self.sticky_dr6
        for index in range(4):
            if self.debug_regs[index] and self.debug_regs[index] == regs["rip"]:
                if self.debug_regs[7] >> (16 + 4 * index) & 3 == 0:
                    self._write_debug_regs(thread, [0] * 8)
                    self._step_alone(thread)
                    self._write_debug_regs(thread, self.debug_regs)
                break
        address = regs["rip"] - 1
        original = dict(self.breakpoints.values()).get(address)
        if original and number == signal.SIGTRAP:
            # Threads that hit another breakpoint meanwhile stay one byte past it, to be
            # reported after the next resume.
            same = [t for t, _ in self.pending if self._regs(t)["rip"] - 1 == address]
            self.pending = [event for event in self.pending if event[0] not in same]
            for hit in [thread, *same]:
                state = self._regs(hit)
                self._memory(address, data=original)
                state["rip"] = address
                self._set_regs(hit, state)
                self._step_alone(hit)
                self._memory(address, data=b"\xcc")
            shown["rip"] = address
        if self.stepping > 0:
            if thread != self.stepping:
                self._run_all()  # and the event is lost
                return
            self.stepping = 0
        status = FREEBSD_SIGNALS.get(number, number) << 8 | 0x7F
        packet = struct.pack("<II40s", thread, status, b"") + self._pack(shown)
        packet += bytes(832) + struct.pack("<16Q", *self.debug_regs[:6], dr6, *bytes(9))
        self.events.sendall(packet)

    @staticmethod
    def _pack(regs: dict[str, int]) -> bytes:
        garbage = struct.unpack("<2I", os.urandom(8))
        small = (garbage[0], regs["fs"], regs["gs"], garbage[1], regs["es"], regs["ds"])
        last = (regs[name] for name in ("rip", "cs", "eflags", "rsp", "ss"))
        return struct.pack("<15QIHHIHH5Q", *(regs[name] for name in WIDE), *small, *last)

    def _teardown(self) -> None:
        if not self.debugging:
            return
        if not self.gone:
            if not self.stopped:
                self._stop_all()
            for address, original in self.breakpoints.values():
                self._memory(address, data=original)
            for thread in self.threads():
                with contextlib.suppress(OSError):
                    self._rewind(thread, [address for address, _ in self.breakpoints.values()])
                    self._write_debug_regs(thread, [0] * 8)
                    ptrace(DETACH, thread)
        self.debugging = self.stopped = False
        self.owner = None
        self.events.close()
        self._reset()

    def _rewind(self, thread: int, addresses: list[int]) -> None:
        """Upstream issue 10: this also moves a thread that already ran a one-byte instruction."""
        regs = self._regs(thread)
        if regs["rip"] - 1 in addresses:
            regs["rip"] -= 1
            self._set_regs(thread, regs)

    # Commands

    def _serve(self, client: socket.socket) -> None:
        def receive(size: int) -> bytes:
            data = b""
            while len(data) < size:
                if not (part := client.recv(size - len(data))):
                    raise HangUp
                data += part
            return data

        magic, command, size = struct.unpack("<III", receive(12))
        assert magic == 0xFFAABBCC
        body = receive(size)
        words = struct.unpack(f"<{size // 4}I", body)
        reply = client.sendall
        ok = struct.pack("<I", SUCCESS)

        if command == 0xBD000501:
            reply(struct.pack("<I", len(self.brand)) + self.brand)
        elif command == 0xBDAA0001:
            names = [] if self.gone else [(b"eboot.bin", self.pid)]
            entries = [(b"SceShellCore", 1), *names]
            reply(ok + struct.pack("<I", len(entries)))
            reply(b"".join(struct.pack("<32si", *entry) for entry in entries))
        elif command == 0xBDAA0002:
            _, address, length = struct.unpack("<IQI", body)
            page = 4096
            parts, place = [], address
            while place < address + length:
                chunk = min(page - place % page, address + length - place)
                parts.append(self._memory(place, chunk).ljust(chunk, b"\0"))
                place += chunk
            reply(ok + b"".join(parts))
        elif command == 0xBDAA0004:
            entries = self._maps()
            reply(ok + struct.pack("<I", len(entries)) + b"".join(entries))
        elif command == 0xBDBB0001:
            self._attach(client, *struct.unpack("<I4sI", body))
        elif not self.debugging:
            reply(struct.pack("<I", ERROR))
            raise HangUp
        elif command == 0xBDBB0002:
            self.log.append(("detach",))
            self._teardown()
            reply(ok)
        elif command == 0xBDBB0003:
            self._breakpoint(*struct.unpack("<IIQ", body))
            reply(ok)
        elif command == 0xBDBB0004:
            self._watchpoint(*struct.unpack("<IIIIQ", body))
            reply(ok)
        elif command == 0xBDBB0005:
            threads = self.threads()
            reply(ok + struct.pack(f"<{len(threads) + 1}I", len(threads), *threads))
        elif command == 0xBDBB0008:
            if words[0] not in self.threads():
                reply(struct.pack("<I", ERROR))
                raise HangUp
            with self._briefly_stopped():
                reply(ok + self._pack(self._regs(words[0])))
        elif command == 0xBDBB0010:
            assert words[0] == 0, "the bridge must not use the pause that does not work"
            if ("continue",) not in self.log:
                self.stdin.write(b"!")
                self.stdin.flush()
            self.log.append(("continue",))
            self._run_all()
            reply(ok)
        elif command == 0xBDBB0011:
            reply(ok + struct.pack("<II32s", words[0], 0, b"worker"))
        elif command == 0xBDBB0013:
            self.stepping = struct.unpack("<i", body)[0]
            if words[0] not in self.threads():
                reply(struct.pack("<I", ERROR))
                return
            self.log.append(("step", words[0]))
            self._run_all(words[0])
            reply(ok)
        else:
            raise AssertionError(f"unexpected command {command:#x}")

    def _maps(self) -> list[bytes]:
        entries = [struct.pack("<32s3QH", b"\x87junk", 0, 0, 0, 0)]
        with open(f"/proc/{self.pid}/maps") as maps:
            for line in maps:
                area, flags, offset, *_ = line.split()
                start, end = (int(part, 16) for part in area.split("-"))
                if start > 1 << 47:
                    continue
                prot = sum(bit for bit, on in ((1, "r"), (2, "w"), (4, "x")) if on in flags)
                name = b"executable" if os.path.basename(self.command[0]) in line else b""
                entries.append(struct.pack("<32s3QH", name, start, end, int(offset, 16), prot))
        return entries

    def _attach(self, client: socket.socket, pid: int, address: bytes, port: int) -> None:
        if self.debugging:
            client.sendall(struct.pack("<I", ALREADY))
            raise HangUp
        if self.connect_back_refused:
            client.sendall(struct.pack("<I", ERROR))
            raise HangUp
        if not self.connect_back:
            return  # as behind a firewall that drops the packets
        if self.intruder:
            place = (socket.inet_ntoa(address), port)
            self.other = socket.create_connection(place, 5, ("127.0.0.2", 0))
        self.events = socket.create_connection((socket.inet_ntoa(address), port), 5)
        if pid != self.pid or self.gone:
            client.sendall(struct.pack("<I", ERROR))
            raise HangUp
        for thread in self.threads():
            ptrace(SEIZE, thread, 0, TRACE_CLONE)
        self.debugging, self.owner = True, client
        client.sendall(struct.pack("<I", SUCCESS))

    def _breakpoint(self, slot: int, enabled: int, address: int) -> None:
        self.log.append(("breakpoint", slot, address if enabled else None))
        if enabled:
            assert slot not in self.breakpoints
            self.breakpoints[slot] = (address, self._memory(address, 1))
            self._memory(address, data=b"\xcc")
        elif slot in self.breakpoints:
            address, original = self.breakpoints.pop(slot)
            with self._briefly_stopped():
                for thread in self.threads():
                    self._rewind(thread, [address])
            self._memory(address, data=original)

    def _watchpoint(self, slot: int, enabled: int, length: int, kind: int, address: int) -> None:
        self.log.append(("hardware", slot, address if enabled else None))
        self.debug_regs[7] &= ~(3 << 2 * slot | 15 << 4 * slot + 16)
        self.debug_regs[slot] = address if enabled else 0
        if enabled:
            self.debug_regs[7] |= 3 << 2 * slot | (kind | 4 * length) << 4 * slot + 16
        with self._briefly_stopped():
            for thread in self.threads():
                self._write_debug_regs(thread, self.debug_regs)
