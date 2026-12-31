"""The bridge, judged by a real gdb over a real process. See fake_ps4debug.py."""

import asyncio
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import until
from fake_ps4debug import FakePs4Debug

from ps4_console_mcp import config, ps4debug
from ps4_console_mcp.gdbstub import GdbServer, Target
from ps4_console_mcp.ps4debug import Client, DebugError

pytestmark = pytest.mark.skipif(
    not (shutil.which("gdb") and shutil.which("gcc") or os.environ.get("CI")),
    reason="needs gdb and gcc",
)
SOURCE = Path(__file__).parent / "fixtures" / "debuggee.c"
CRASHES, EXITS, SIGNALS, LATE_THREAD = "1", "2", "3", "4"


def line(mark: str) -> int:
    lines = SOURCE.read_text().splitlines()
    return next(number for number, text in enumerate(lines, 1) if text.endswith("// " + mark))


@pytest.fixture(scope="session")
def program(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("debuggee") / "debuggee"
    flags = "-g -O1 -fno-inline -fPIE -pie -fcf-protection=none -pthread".split()
    subprocess.run(["gcc", *flags, "-o", path, SOURCE], check=True)
    return path


def disassembly(program: Path) -> str:
    command = ["objdump", "-d", "--no-show-raw-insn", "--disassemble=turn", program]
    return subprocess.check_output(command, text=True)


class Session:
    def __init__(self, fake: FakePs4Debug, program: Path):
        self.fake, self.program = fake, program
        self.base = 0
        self.symbols = {}
        for row in subprocess.check_output(["nm", "--defined-only", program], text=True).split(
            "\n"
        ):
            if row:
                address, _, name = row.split()
                self.symbols[name] = int(address, 16)

    def address(self, name: str) -> int:
        return self.base + self.symbols[name]

    async def start(self, pause_at: str = "turn") -> None:
        self.client = await Client.connect("127.0.0.1", self.fake.port)
        maps = await self.client.maps(self.fake.pid)
        self.base = min(m.start for m in maps if m.name == "executable")
        await self.client.attach(self.fake.pid, 0)
        self.target = Target(self.client, self.fake.pid, self.address(pause_at))
        await self.target.pause()
        await asyncio.wait_for(self.target.wait(), 5)
        self.server = GdbServer(self.target)
        config.runtime_dir().mkdir(parents=True, exist_ok=True)
        self.socket = config.runtime_dir() / "gdb.sock"
        await self.server.start(self.socket)

    async def gdb(self, *commands: str, timeout: float = 20) -> str:
        setup = [
            "set architecture i386:x86-64",
            "set debuginfod enabled off",
            "set may-call-functions off",
            f"symbol-file -o {self.base:#x} {self.program}",
            f"target remote {self.socket}",
        ]
        args = [arg for command in (*setup, *commands) for arg in ("-ex", command)]
        process = await asyncio.create_subprocess_exec(
            *("gdb", "-nx", "-q", "-batch", *args),
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout)
        finally:
            if process.returncode is None:
                process.kill()
        print(output.decode())  # shown when a test fails
        return output.decode()

    def memory(self, name: str, size: int) -> bytes:
        """As the app has it, breakpoints included."""
        with open(f"/proc/{self.fake.pid}/mem", "rb", buffering=0) as memory:
            memory.seek(self.address(name))
            return memory.read(size)

    def turns(self) -> int:
        return int.from_bytes(self.memory("g_counter", 4), "little")

    async def assert_free(self) -> None:
        """Nobody holds the app any more, and its code is as it was."""
        await until(lambda: not self.fake.debugging)
        before = self.turns()
        await until(lambda: self.turns() > before + 3)
        start = self.symbols["twice"]
        assert self.memory("twice", 64) == self.program.read_bytes()[start : start + 64]


@pytest.fixture
async def debug(program):
    sessions = []

    async def begin(mode: str = "0", **options) -> Session:
        fake = FakePs4Debug([str(program), mode]).start()
        session = Session(fake, program)
        sessions.append(session)
        await session.start(**options)
        return session

    yield begin
    for session in sessions:
        if hasattr(session, "server"):
            await session.server.stop()
        session.fake.stop()


def values(output: str) -> list[int]:
    return [int(value) for value in re.findall(r"^\$\d+ = (-?\d+)", output, re.M)]


async def test_shows_where_it_stopped(debug):
    session = await debug()
    output = await session.gdb("bt", "info threads", "print counter->turns == g_counter.turns")
    assert re.search(r"#0 .*turn \(counter=.*debuggee\.c", output)
    assert re.search(r"#1 .* in main \(", output)
    assert len(re.findall(r"Thread \d+ \(worker\)", output)) == 2
    assert values(output) == [1]
    await session.assert_free()


async def test_breakpoint_with_arguments_and_finish(debug):
    session = await debug()
    output = await session.gdb(
        "break twice", "continue", "print value == g_counter.turns", "finish", "print $rax % 2"
    )
    assert "Breakpoint 1, " in output and "Value returned" in output
    assert values(output)[0] == 1 and values(output)[-1] == 0
    await session.assert_free()


async def test_each_pass_is_hit_once(debug):
    session = await debug()
    output = await session.gdb("break twice", *["continue", "print value"] * 6)
    seen = values(output)
    assert seen == list(range(seen[0], seen[0] + 6))


async def test_step_after_a_breakpoint_runs_one_instruction(debug):
    """The payload already ran the first one: taking its word would skip the second."""
    session = await debug()
    where = "print (long)$pc - (long)&twice"
    output = await session.gdb(
        "disassemble twice", "break *twice", "continue", *[where, "stepi"] * 3, where
    )
    listing = [int(offset) for offset in re.findall(r"<\+(\d+)>:", output)]
    after = session.symbols["turn"] - session.symbols["twice"]
    assert values(output)[:2] == listing == [0, 3]
    assert after < values(output)[2] < values(output)[3]


async def test_next_goes_over_a_call(debug):
    session = await debug()
    output = await session.gdb(
        f"break {line('first in turn')}", "continue", "next", "next", "print doubled"
    )
    assert "after twice" in output
    assert values(output)[0] % 2 == 0


async def test_watchpoint_names_the_writer(debug):
    session = await debug()
    output = await session.gdb("watch g_counter.total", "continue", "continue", "bt 1")
    assert len(re.findall(r"Hardware watchpoint 1: g_counter.total", output)) == 3
    old, new = re.findall(r"(?:Old|New) value = (\d+)", output)[:2]
    assert int(new) > int(old)
    assert re.search(r"#0 .*turn", output)
    await session.assert_free()


async def test_a_watched_write_under_a_breakpoint_is_seen(debug):
    """The payload runs that instruction by itself and hides that it was a watched write."""
    session = await debug()
    code = disassembly(session.program)
    store = int(re.search(r"^ *(\w+):\s+mov +%e\w+,\(%r\w+\)$", code, re.M)[1], 16)
    output = await session.gdb(
        *(f"break *{session.base + store:#x}", "continue", "watch g_counter.turns"),
        *("continue", "print g_counter.turns", "continue", "print g_counter.turns"),
    )
    hit, watched = values(output)
    assert hit == watched
    assert "Hardware watchpoint 2: g_counter.turns" in output.split(f"$1 = {hit}")[1]


async def test_a_thread_born_later_is_watched_from_the_next_stop_on(debug):
    session = await debug(LATE_THREAD)
    output = await session.gdb(
        "tbreak late_started", "watch g_late", "continue", "continue", "bt 1"
    )
    assert "Hardware watchpoint 2: g_late" in output.split("Temporary breakpoint 1, ")[1]
    assert re.search(r"#0 .*late \(", output)


async def test_a_crash_is_caught_and_cannot_be_continued(debug):
    session = await debug(CRASHES)
    output = await session.gdb("continue", "bt 2", "print nowhere", "continue")
    assert "received signal SIGSEGV" in output
    assert re.search(r"#0 .*crash \(nowhere=0x0\)", output)
    assert session.fake.log.count(("continue",)) == 1
    assert session.server.ended == "detached"
    await until(lambda: session.fake.poll() is not None)  # the crash then follows its course


async def test_the_app_exiting_is_told_apart(debug):
    session = await debug(EXITS)
    output = await session.gdb("continue")
    assert "exited normally" in output
    assert session.server.ended == "app exited"


async def test_losing_the_connection_is_told_apart(debug):
    session = await debug()
    running = asyncio.create_task(session.gdb("break crash", "continue"))
    await until(lambda: ("continue",) in session.fake.log)
    session.client._writer.transport.abort()
    await running
    assert session.server.ended.startswith("connection lost")
    await session.assert_free()


async def test_other_signals_stop_but_do_not_end_it(debug):
    session = await debug(SIGNALS)
    output = await session.gdb("continue", "break twice", "continue", "print value")
    assert "received signal SIGUSR1" in output
    assert values(output)[0] > 200


async def test_nothing_is_ever_written(debug):
    session = await debug()
    output = await session.gdb(
        "set var g_other = 1234567", "print $rax = 5", "print twice(3)", "print g_other == 1234567"
    )
    assert "Cannot access memory" in output
    assert "Could not write register" in output
    assert "may-call-functions is off" in output
    assert values(output)[-1] == 0


async def test_unmapped_memory_is_an_error_not_zeros(debug):
    session = await debug()
    assert await session.client.read(session.fake.pid, 0x10, 4) == bytes(4)
    output = await session.gdb("print *(int*)0x10")
    assert "Cannot access memory at address 0x10" in output


async def test_gdb_sees_the_code_without_our_breakpoints(debug):
    session = await debug()
    output = await session.gdb("x/1bx twice", "break *twice", "continue", "x/1bx twice")
    assert session.fake.log[-2:] == [("continue",), ("detach",)]  # it was in place all along
    first, second = re.findall(r"<twice>:\s+(0x\w+)", output)
    assert first == second != "0xcc"


async def test_an_interrupt_stops_it(debug):
    session = await debug()
    target = session.target
    await target.resume()
    assert target.running
    await target.pause()
    await target.pause()
    await asyncio.wait_for(target.wait(), 5)
    assert not target.running and target.signal == 2 and target.reason == ""
    assert not session.fake.breakpoints


async def test_one_byte_instructions_use_the_debug_registers(debug):
    session = await debug()
    code = session.program.read_bytes()
    start = session.symbols["twice"]
    offset = code.index(0xC3, start)
    place = session.base + offset
    await session.target.add_breakpoint(place)
    await session.target.resume()
    await asyncio.wait_for(session.target.wait(), 5)
    shown = await session.target.shown_regs(session.target.thread)
    assert shown["rip"] == place and session.target.reason == "swbreak:;"
    assert not session.fake.breakpoints


async def test_debug_registers_run_out(debug):
    session = await debug()
    base = session.address("g_counter")
    for index in range(3):
        await session.target.add_watchpoint(base + 4 * (index - 1), 4)
    with pytest.raises(DebugError, match="no hardware"):
        await session.target.add_watchpoint(base + 8, 4)
    with pytest.raises(DebugError, match="aligned"):
        await session.target.add_watchpoint(base + 1, 4)
    assert len(session.target.watchpoints) == 3


async def test_a_dead_gdb_frees_the_app(debug):
    session = await debug()
    running = asyncio.create_task(session.gdb("break crash", "continue"))
    await until(lambda: ("continue",) in session.fake.log)
    running.cancel()
    await asyncio.wait([running])
    await asyncio.wait_for(session.server.done.wait(), 5)
    await session.assert_free()


async def test_stopping_the_bridge_frees_the_app(debug):
    session = await debug()
    await session.target.add_breakpoint(session.address("twice"))
    await session.server.stop()
    assert session.server.ended == "detached"
    await session.assert_free()


async def test_only_one_gdb_and_a_private_socket(debug):
    session = await debug()
    assert session.socket.stat().st_mode & 0o777 == 0o600
    first = await asyncio.open_unix_connection(str(session.socket))
    first[1].write(b"$?#3f")
    assert (await first[0].readuntil(b"#")).startswith(b"+$T02thread:")
    second = await asyncio.open_unix_connection(str(session.socket))
    assert await second[0].read() == b""
    first[1].close()


async def test_garbage_does_not_break_it(debug):
    session = await debug()
    reader, writer = await asyncio.open_unix_connection(str(session.socket))

    async def ask(body: bytes) -> bytes:
        writer.write(b"$" + body + b"#%02x" % (sum(body) & 0xFF))
        assert await reader.readexactly(1) == b"+"
        answer = (await reader.readuntil(b"#"))[1:-1]
        await reader.readexactly(2)
        return answer

    writer.write(b"\x03noise$g#00")
    assert await reader.readexactly(1) == b"-"
    failing = (b"m", b"m-1,4", b"mffffffffffffffff,10", b"m10000000000000000,1", b"pzz", b"pffff")
    for packet in (
        *failing,
        b"Hg7fffffff",
        b"Tzz",
        b"Z0",
        b"Z2,10,3",
        b"X0,0:",
        b"G00",
        b"vCont;x",
    ):
        assert await ask(packet) == b"E01", packet
    for packet in (b"", b"!", b"vMustReplyEmpty", b"Z4,10,4", b"qNothing"):
        assert await ask(packet) == b"", packet
    assert (await ask(b"?")).startswith(b"T02thread:")
    writer.close()


async def test_an_interrupt_may_race_with_a_stop(debug, monkeypatch):
    session = await debug()
    target, client = session.target, session.client
    await target.add_breakpoint(session.address("twice"))
    read = client.read

    async def slow_read(*args):
        await asyncio.sleep(0.1)  # long enough for the breakpoint to be hit
        return await read(*args)

    for _ in range(3):
        await target.resume()
        monkeypatch.setattr(client, "read", slow_read)
        pause = asyncio.create_task(target.pause())
        await asyncio.sleep(0.01)
        await asyncio.wait_for(target.wait(), 5)
        await pause
        monkeypatch.setattr(client, "read", read)
        assert target.reason == "swbreak:;" and not target.running
        assert [address for address, _ in session.fake.breakpoints.values()] == [
            session.address("twice")
        ]


async def test_an_interrupt_during_resume_is_not_lost(debug):
    session = await debug()
    await session.target.add_breakpoint(session.address("crash"))  # never reached
    resume = asyncio.create_task(session.target.resume())
    await asyncio.sleep(0)
    await session.target.pause()
    await resume
    await asyncio.wait_for(session.target.wait(), 5)
    assert session.target.signal == 2


async def step_asleep(debug) -> Session:
    """The main thread is told to step, but it is blocked."""
    session = await debug(pause_at="tick")
    target = session.target
    await target.add_breakpoint(session.address("turn"))
    await target.resume()
    await asyncio.wait_for(target.wait(), 5)
    assert target.thread == session.fake.pid
    target.breakpoints.clear()
    await target.resume(target.thread)  # answered by the bridge
    session.fake.asleep = True
    await target.resume(target.thread)
    assert target.running
    return session


async def test_an_interrupt_stops_a_step_that_does_not_end(debug):
    session = await step_asleep(debug)
    await session.target.pause()
    await asyncio.wait_for(session.target.wait(), 3)
    assert session.target.signal == 2 and session.target.thread != session.fake.pid


async def test_an_interrupt_is_not_lost_when_the_step_ends_first(debug):
    session = await debug()
    target = session.target
    await target.add_watchpoint(session.address("g_counter"), 4)
    await target.resume()
    await target.wait()
    assert target.reason.startswith("watch:")  # which leaves its bit in DR6
    for _ in range(5):
        await target.resume(target.thread)
        await target.pause()
        await asyncio.wait_for(target.wait(), 5)
        assert (target.signal, target.reason) == (2, "")


async def test_a_system_call_is_not_stepped_into(debug):
    """Blocked there, the thread would keep the trap for after the detach."""
    session = await debug()
    target = session.target
    regs = await target.regs(target.thread)
    maps = [m for m in await session.client.maps(session.fake.pid) if m.prot == 5]
    libc = max(maps, key=lambda m: m.end - m.start)
    code = await target.read(libc.start, 1 << 20)
    target._regs[target.thread] = {**regs, "rip": libc.start + code.index(b"\x0f\x05")}
    target._before = None
    with pytest.raises(DebugError, match="system call"):
        await target.resume(target.thread)
    assert not target.running


async def test_detach_after_interrupting_a_step_still_waits(debug):
    session = await step_asleep(debug)
    await session.target.pause()
    await session.server.stop()
    assert not session.target.running
    await session.assert_free()


async def test_gdb_has_time_to_hear_that_the_app_exited(debug):
    session = await debug(EXITS)
    reader, writer = await asyncio.open_unix_connection(str(session.socket))
    writer.write(b"$vCont;c#a8")
    assert (await reader.readuntil(b"#")).endswith(b"$W00#")
    assert await reader.readexactly(2) == b"b7"
    await asyncio.sleep(0.2)
    assert not session.server.done.is_set()
    writer.write(b"+")
    await asyncio.wait_for(session.server.done.wait(), 3)


async def test_detach_in_the_middle_of_a_step_stops_first(debug):
    session = await step_asleep(debug)
    await session.server.stop()
    assert session.fake.log[-2][:2] == ("breakpoint", 29)
    assert session.fake.log[-1] == ("detach",)
    await session.assert_free()


async def test_a_thread_asleep_in_a_system_call_is_not_stepped(debug):
    session = await debug()
    target = session.target
    (sleeping,) = set(target.threads) - {target.thread}
    for _ in range(50):
        rip = (await target.regs(sleeping))["rip"]
        if await target.read(rip - 2, 2) == b"\x0f\x05":
            break
        await target.resume()
        await target.pause()
        await target.wait()
    with pytest.raises(DebugError, match="system call"):
        await target.resume(sleeping)
    assert not target.running


async def test_the_payload_removes_the_breakpoints_on_detach(debug):
    """Only then does it rescue the threads that hit one and were not reported yet."""
    session = await debug()
    await session.target.add_breakpoint(session.address("twice"))
    await session.target.resume()
    await asyncio.wait_for(session.target.wait(), 5)
    await session.server.stop()
    assert session.fake.log[-2:] == [("continue",), ("detach",)]
    await session.assert_free()


async def test_two_watchpoints_are_told_apart(debug):
    session = await debug()
    turns = session.address("g_counter")
    await session.target.add_watchpoint(turns, 4)
    await session.target.add_watchpoint(turns + 8, 8)
    seen = []
    for _ in range(6):
        await session.target.resume()
        await asyncio.wait_for(session.target.wait(), 5)
        seen.append(session.target.reason)
    assert seen == seen[:2] * 3 and seen[0] != seen[1]


async def test_threads_that_stop_together(debug):
    """The one not reported yet has run its int3: gdb must see the breakpoint's address."""
    session = await debug()
    target = session.target
    places = {session.address("twice"), session.address("tick")}
    for place in places:
        await target.add_breakpoint(place)
    together = 0
    for _ in range(300):
        await target.resume()
        await asyncio.wait_for(target.wait(), 5)
        for thread in set(target.threads) - {target.thread}:
            real = (await session.client.regs(thread))["rip"]
            if real - 1 in places:
                together += 1
                assert (await target.shown_regs(thread))["rip"] == real - 1
                with pytest.raises(DebugError, match="waiting"):
                    await target.resume(thread)
        if together > 3:
            break
    assert together
    await session.server.stop()
    await session.assert_free()


# The client alone


async def test_a_firewall_is_named(program, monkeypatch):
    monkeypatch.setattr(ps4debug, "CONNECT_BACK_TIMEOUT", 0.3)
    fake = FakePs4Debug([str(program)]).start()
    fake.connect_back = False
    try:
        client = await Client.connect("127.0.0.1", fake.port)
        with pytest.raises(DebugError, match="ufw allow from 127.0.0.1 to any port"):
            await client.attach(fake.pid, 0)
        assert client.lost
    finally:
        fake.stop()


async def test_a_firewall_that_refuses_is_named_too(program):
    fake = FakePs4Debug([str(program)]).start()
    fake.connect_back_refused = True
    try:
        client = await Client.connect("127.0.0.1", fake.port)
        with pytest.raises(DebugError, match="ufw allow from"):
            await client.attach(fake.pid, 0)
    finally:
        fake.stop()


async def test_events_come_only_from_the_console(program):
    fake = FakePs4Debug([str(program)]).start()
    fake.intruder = True
    try:
        client = await Client.connect("127.0.0.1", fake.port)
        await client.attach(fake.pid, 0)
        assert await asyncio.to_thread(fake.other.recv, 1) == b""
        assert client._events[1].get_extra_info("peername")[0] == "127.0.0.1"
        client.close()
    finally:
        fake.stop()


async def test_another_version_is_refused(program):
    fake = FakePs4Debug([str(program)])
    fake.brand = b"ps4debug-NG by Pharaoh2k v1.4.0\x001.3"
    fake.start()
    try:
        with pytest.raises(DebugError, match=r"v1\.4\.0"):
            await Client.connect("127.0.0.1", fake.port)
    finally:
        fake.stop()


async def test_a_second_debugger_is_refused(debug):
    session = await debug()
    other = await Client.connect("127.0.0.1", session.fake.port)
    with pytest.raises(DebugError, match="already debugging"):
        await other.attach(session.fake.pid, 0)
    assert session.fake.debugging


async def test_a_cancelled_exchange_is_not_mistaken_for_the_next(debug):
    session = await debug()
    task = asyncio.create_task(session.client.maps(session.fake.pid))
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.wait([task])
    with pytest.raises(ps4debug.SessionLost):
        await session.client.processes()
    await session.assert_free()


async def test_an_interrupted_step_is_forgotten_on_attach(debug):
    session = await debug()
    assert session.fake.stepping == -1
