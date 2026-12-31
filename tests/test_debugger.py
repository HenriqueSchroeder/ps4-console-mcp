"""The debug tools, from the MCP call down to a real gdb and a real process."""

import asyncio
import contextlib
import hashlib
import json
import os
import resource
import shutil
import signal
import struct
import subprocess
import time
import tracemalloc

import pytest
from conftest import (
    CRASHES,
    EXITS,
    LATE_THREAD,
    OPTIMIZED,
    QUIET_SIGNALS,
    SIGNALS,
    VALUES,
    compile_debuggee,
    line,
    needs_gdb,
    until,
)
from conftest import running as serving
from fake_ps4debug import FakePs4Debug
from mcp.server.mcpserver.exceptions import ToolError

from ps4_console_mcp import config, debugger, payload, protocol, ps4debug, server
from ps4_console_mcp.gdb import Gdb, _Parser, check_expression
from ps4_console_mcp.gdbstub import MAX_REFUSALS
from ps4_console_mcp.ps4debug import Client, DebugError

pytestmark = needs_gdb


class App:
    """The program, open on the fake console, with a daemon that knows where it is."""

    def __init__(self, fake, daemon, program):
        self.fake, self.daemon, self.program = fake, daemon, program

    async def attach(self, stop_at: str = "turn", **options) -> dict:
        return await server.debug_attach(str(self.program), stop_at, **options)

    async def assert_free(self) -> None:
        """Nobody holds it and it runs: a frozen process does not use the processor."""
        await until(lambda: not self.fake.debugging)

        def switches() -> int:
            status = open(f"/proc/{self.fake.pid}/status").read()
            return int(status.split("\nvoluntary_ctxt_switches:")[1].split()[0])

        before = switches()
        await until(lambda: switches() > before + 3)
        await until(lambda: not self.daemon.debugger.session)
        assert not (config.cache_dir() / "debugged.elf").exists()
        assert not config.debug_session_path().exists()


@pytest.fixture
async def app(daemon, program):
    """Call it with a mode of the program."""
    started = []

    def begin(mode: str = "0", program=program) -> App:
        fake = FakePs4Debug([str(program), mode]).start()
        started.append(fake)
        daemon.debugger.port, daemon.debugger.event_port = fake.port, 0
        return App(fake, daemon, program)

    async with serving(daemon):
        yield begin
    for fake in started:
        assert not fake.debugging  # the daemon let it go
        fake.stop()


# Using it


async def test_a_debugging_session(app):
    app = app()
    found = await app.attach()
    assert found["state"] == "stopped" and found["why"] == "paused near turn"
    assert found["stack"][0].startswith("#0 turn at debuggee.c:")
    assert found["stack"][1].startswith("#1 main at debuggee.c:")
    assert config.debug_session_path().exists()

    found = await server.debug_break("twice")
    assert found["at"][0].startswith("twice at debuggee.c:")
    assert found["breakpoints"] == ["break twice"]
    found = await server.debug_continue()
    assert found["why"] == "breakpoint at twice"
    value = int(found["arguments"]["value"])
    assert found["locals"] == {"result": str(2 * value)}
    assert await server.debug_print("value + 1") == str(value + 1)
    assert await server.debug_print("counter->turns", frame=1) == str(value)
    assert "twice" in await server.debug_print("$rip")

    found = await server.debug_step("out")
    assert found["returned"] == str(2 * value) and found["stack"][0].startswith("#0 turn")
    found = await server.debug_step("over")
    assert found["why"] == "step done"

    assert (await server.debug_break("twice", remove=True))["breakpoints"] == []
    place = f"debuggee.c:{line('after twice')}"
    await server.debug_break(place)
    found = await server.debug_continue()
    assert found["why"] == f"breakpoint at {place}"
    assert found["stack"][0].startswith(f"#0 turn at {place}")

    assert await server.debug_detach() == "detached"
    assert await server.debug_detach() == "nothing was being debugged"
    await app.assert_free()


async def test_step_into_and_over_a_call(app):
    app = app()
    await app.attach()
    call_line = line("first in turn") + 1
    await server.debug_break(f"debuggee.c:{call_line}")
    await server.debug_continue()
    assert (await server.debug_step("into"))["stack"][0].startswith("#0 twice")
    await server.debug_continue()
    assert (await server.debug_step("over"))["stack"][0].startswith("#0 turn")


async def test_state_shows_threads_and_frames(app):
    await app().attach()
    await server.debug_break("tick")
    found = await server.debug_state()
    assert len(found["threads"]) == 2 and found["breakpoints"] == ["break tick"]
    assert found["arguments"].keys() == {"counter"}
    assert "turns" in (await server.debug_state(frame=1))["locals"]
    other = next(
        int(t.split()[0]) for t in found["threads"] if int(t.split()[0]) != found["thread"]
    )
    seen = await server.debug_state(thread=other)
    assert seen["thread"] == other and not seen["stack"][0].startswith("#0 turn")
    with pytest.raises(ToolError, match="(?i)thread"):
        await server.debug_state(thread=77)


async def test_a_watched_variable(app):
    app = app()
    await app.attach()
    found = await server.debug_watch("counter->total")
    assert found["size"] == 8 and found["breakpoints"] == ["watch counter->total"]
    found = await server.debug_continue()
    assert found["why"].startswith("counter->total changed from ")
    old, new = (int(word) for word in found["why"].split() if word.isdecimal())
    assert new > old and found["stack"][0].startswith("#0 turn")
    assert (await server.debug_watch("counter->total", remove=True))["breakpoints"] == []
    assert (await server.debug_continue(timeout=1)) == {"state": "running"}


async def test_registers_that_a_call_may_have_changed(app, values):
    """clang says that an argument is in one during the call, and gdb showed what was there."""
    await app(program=values).attach()
    await server.debug_break("bump")
    await server.debug_continue()
    for name in ("rax", "rcx", "rdx", "rsi", "rdi", "r8", "r9", "r10", "r11"):
        await server.debug_print(f"${name}")
        with pytest.raises(ToolError, match="not available in this frame"):
            await server.debug_print(f"${name}", frame=1)
        with pytest.raises(ToolError, match="not available in this frame"):
            await server.debug_watch(f"*(int*)${name}", frame=1)
    for name in ("rip", "rsp", "rbp", "rbx", "r12", "r13", "r14", "r15"):
        await server.debug_print(f"${name}", frame=1)
    count = int(await server.debug_print("count", frame=1))
    assert (await server.debug_state(frame=1))["arguments"] == {"count": str(count)}
    found = await server.debug_step("out")
    assert found["stack"][0].startswith("#0 turn")
    await server.debug_print("$rdi")


async def test_functions_that_ended_in_a_jump_share_no_registers(app, optimized):
    """gdb rebuilds the frames of tail calls, on top of the same stack pointer."""
    await app(program=optimized).attach()
    await server.debug_break(f"optimized.c:{line('clobbered', OPTIMIZED)}")
    found = await server.debug_continue()
    assert [one.split()[1] for one in found["stack"]][:4] == ["clobber", "tail2", "tail1", "turn"]
    for frame in (1, 2, 3):
        with pytest.raises(ToolError, match="not available in this frame"):
            await server.debug_print("$rdi", frame=frame)


async def test_floating_point_registers_are_not_made_up(app, optimized):
    await app(program=optimized).attach()
    for function, returned in (("scaled", "unknown"), ("point", "unknown"), ("pair", "{first = 3")):
        await server.debug_break(function)
        await server.debug_continue()
        if function == "scaled":
            with pytest.raises(ToolError, match="floating-point register"):
                await server.debug_print("value")
        found = await server.debug_step("out")
        assert found["returned"].startswith(returned)
        await server.debug_break(function, remove=True)


@pytest.mark.parametrize("function", ["empty", "longer", "wide"])
async def test_returned_values_that_only_look_whole(app, values, function):
    await app(program=values).attach()
    await server.debug_break(function)
    await server.debug_continue()
    assert (await server.debug_step("out"))["returned"].startswith("unknown")


async def test_a_crash_with_a_broken_stack_is_told(app, optimized):
    await app(CRASHES, program=optimized).attach()
    found = await server.debug_continue()
    assert "crashed with SIG" in found["why"] and found["stack"][0].startswith("#0 main")
    assert (await server.debug_state())["why"] == found["why"]
    assert await server.debug_print("$rsp") == "0x10"


async def test_callers_that_cannot_be_reached_without_the_registers(app, values, monkeypatch):
    """A prologue that realigns the stack may leave the only way to the caller in r10."""
    await app(program=values).attach()
    await server.debug_break("bump")
    asked = Gdb.command

    async def refuse(self, text):
        if text.startswith("-stack-list-arguments") and not text.endswith(" 0 0"):
            raise DebugError("-stack-list-arguments: Not enough frames in stack.")
        return await asked(self, text)

    monkeypatch.setattr(Gdb, "command", refuse)
    found = await server.debug_continue()
    assert found["stack"][0].startswith("#0 bump") and "record=0x" in found["stack"][0]
    assert found["stack"][1].startswith("#1 turn") and found["stack"][1].endswith("(?=...)")


async def test_a_reference_is_printed_with_its_value(app, values):
    await app(program=values).attach()
    await server.debug_break("through")
    await server.debug_continue()
    address, value = (await server.debug_print("reference")).split(": ")
    assert address.startswith("@0x") and value == await server.debug_print("g_array[1]")


async def test_an_inlined_function_shares_the_registers(app, values):
    await app(program=values).attach()
    await server.debug_break(f"values.cpp:{line('inlined', VALUES)}")
    found = await server.debug_continue()
    assert [one.split()[1] for one in found["stack"]] == ["inlined", "turn", "main"]
    assert await server.debug_print("$rdi", frame=1) == await server.debug_print("$rdi")
    with pytest.raises(ToolError, match="not available in this frame"):
        await server.debug_print("$rdi", frame=2)


async def test_what_cannot_be_watched(app):
    await app().attach()
    with pytest.raises(ToolError, match="pick one field"):
        await server.debug_watch("g_counter")
    with pytest.raises(ToolError, match="pick one field"):
        await server.debug_watch("*(int *)((char *)&g_counter + 1)")
    with pytest.raises(ToolError, match="Cannot access memory"):
        await server.debug_watch("*(int *)0")
    with pytest.raises(ToolError, match="not located in memory"):
        await server.debug_watch("$rax")
    for name in ("g_other", "g_late", "g_mode"):
        await server.debug_watch(name)
    with pytest.raises(ToolError, match="no debug register left"):
        await server.debug_watch("g_counter.turns")
    assert len((await server.debug_state())["breakpoints"]) == 3
    with pytest.raises(ToolError, match="there is no watch on nothing"):
        await server.debug_watch("nothing", remove=True)


async def test_buttons_work_while_a_breakpoint_is_awaited(app, console):
    await app().attach()
    waiting = asyncio.create_task(server.debug_continue(timeout=20))
    await server.press(["CROSS"], screenshot=False)
    assert console.pressed == ["CROSS", "-CROSS"] and not waiting.done()
    found = await server.debug_pause()
    assert found["why"] == "paused near turn"
    assert (await waiting)["state"] == "stopped"


async def test_running_app_is_waited_for_and_paused(app):
    app = app()
    await app.attach()
    assert await server.debug_continue(timeout=1) == {"state": "running"}
    assert await server.debug_wait(timeout=1) == {"state": "running"}
    assert (await server.debug_state())["state"] == "running"
    for refused in (server.debug_print("g_other"), server.debug_break("tick")):
        with pytest.raises(ToolError, match="the app is running"):
            await refused
    assert (await server.debug_pause())["state"] == "stopped"
    assert (await server.debug_pause())["state"] == "stopped"
    assert int(await server.debug_print("g_other")) > 0


async def test_an_app_that_cannot_be_paused_any_more(app):
    app = app(LATE_THREAD)
    await app.attach("turn")
    session = app.daemon.debugger.session
    await server.debug_break("late_started")
    assert "late_started" in (await server.debug_continue())["why"]
    await server.debug_break("late_started", remove=True)
    session.target.pause_at = int(await server.debug_print("(unsigned long)&crash"))  # never
    await server.debug_continue(timeout=1)
    for _ in range(2):
        assert await server.debug_pause(timeout=1) == {"state": "running"}
    await server.debug_detach()
    await app.assert_free()


async def test_a_crash_is_caught_and_only_inspected(app):
    app = app(CRASHES)
    await app.attach()
    found = await server.debug_continue()
    assert "crashed with SIGSEGV" in found["why"]
    assert found["stack"][0].startswith(f"#0 crash at debuggee.c:{line('crash')}")
    assert await server.debug_print("nowhere") in ("0x0", "(volatile int *) 0x0")
    for refused in (server.debug_continue(), server.debug_step("over")):
        with pytest.raises(ToolError, match="cannot go on"):
            await refused
    await server.debug_detach()

    def dying() -> bool:
        """Saving the core dump may take long."""
        if app.fake.poll() is not None:
            return True
        with open(f"/proc/{app.fake.pid}/status") as status:
            return "CoreDumping:\t1" in status.read()

    await until(dying)


@pytest.mark.parametrize("mode,name", [(SIGNALS, "SIGUSR1"), (QUIET_SIGNALS, "SIGURG")])
async def test_other_signals_are_told(app, mode, name):
    """Also those that gdb would pass on without a word."""
    await app(mode).attach()
    assert f"signal {name}. It cannot be passed on" in (await server.debug_continue())["why"]
    assert (await server.debug_continue())["state"] == "stopped"


async def test_the_app_ends(app):
    app = app(EXITS)
    await app.attach()
    assert await server.debug_continue() == {"state": "ended", "why": "the app ended"}
    with pytest.raises(ToolError, match=r"nothing is being debugged.*the app ended"):
        await server.debug_state()
    assert not config.debug_session_path().exists()


async def test_a_step_that_was_refused_says_why(app, monkeypatch):
    app = app()
    await app.attach()

    async def refuse(step=None):
        raise DebugError("this thread is in a system call")

    target = app.daemon.debugger.session.target
    with monkeypatch.context() as patch:
        patch.setattr(target, "resume", refuse)
        with pytest.raises(ToolError, match="in a system call"):
            await server.debug_step("over")
        assert "could not go on: this thread is in" in (await server.debug_state())["why"]
    assert (await server.debug_step("over"))["why"] == "step done"


async def test_a_breakpoint_that_cannot_be_placed_says_why(app):
    app = app()
    await app.attach()
    app.daemon.debugger.session.target.breakpoints = set(range(100))  # no room left
    await server.debug_break("twice")
    with pytest.raises(ToolError, match=r"annot insert breakpoint.*break twice: remove it"):
        await server.debug_continue()
    app.daemon.debugger.session.target.breakpoints = set()
    assert (await server.debug_continue())["why"] == "breakpoint at twice"


# The app is never left frozen


async def test_forgotten_app_is_let_go(app, monkeypatch):
    app = app()
    await app.attach()
    monkeypatch.setattr(debugger, "IDLE_STOPPED", 0.4)
    await app.assert_free()
    with pytest.raises(ToolError, match="without a debug call"):
        await server.debug_state()


async def test_app_stopped_with_nobody_waiting_is_let_go(app, monkeypatch):
    app = app()
    await app.attach()
    await server.debug_watch("g_mode")
    await server.debug_continue(timeout=1)
    monkeypatch.setattr(debugger, "IDLE_STOPPED", 0.4)
    await asyncio.sleep(1.5)
    assert app.daemon.debugger.session  # running: it bothers nobody
    await app.daemon.debugger.session.gdb.command("-exec-interrupt")
    await app.assert_free()


async def test_stopping_the_daemon_lets_the_app_go(app):
    app = app()
    await app.attach()
    await protocol.call({"cmd": "stop"}, autostart=False)
    await app.assert_free()


async def test_gdb_dying_lets_the_app_go(app):
    app = app()
    await app.attach()
    app.daemon.debugger.session.gdb._process.kill()
    await app.assert_free()
    with pytest.raises(ToolError, match="gdb ended"):
        await server.debug_state()


async def test_resting_the_console_lets_the_app_go(app, console):
    app = app()
    await app.attach()
    assert (await protocol.call({"cmd": "rest_mode"}))["confirmed"] and console.standby
    await app.assert_free()


async def test_abandoned_wait_keeps_the_session(app):
    app = app()
    await app.attach()
    with pytest.raises(protocol.DaemonError, match="no answer"):
        await protocol.call({"cmd": "debug_continue"}, timeout=0.5)
    assert (await server.debug_pause())["state"] == "stopped"


async def test_abandoned_attach_lets_the_app_go(app):
    app = app()
    request = {"cmd": "debug_attach", "elf": str(app.program), "stop_at": "crash"}
    with pytest.raises(protocol.DaemonError, match="no answer"):
        await protocol.call(request, timeout=2)
    await until(lambda: ("detach",) in app.fake.log)
    await app.assert_free()


async def test_stop_at_never_reached(app):
    app = app()
    with pytest.raises(ToolError, match="did not get to crash in 1 s"):
        await app.attach("crash", timeout=1)
    await app.assert_free()
    assert (await app.attach())["state"] == "stopped"


async def test_newer_client_does_not_replace_a_daemon_that_is_debugging(app):
    app = app()
    await app.attach()
    newer = {"cmd": "status", "version": "999.0"}
    assert (await protocol.call(newer, autostart=False))["debugging"] is True
    await server.debug_detach()
    with pytest.raises(protocol.DaemonError):
        await protocol.call(newer, autostart=False)


async def left_behind(app) -> Client:
    """A session whose computer vanished: its sockets are open, and nobody is there."""
    client = await Client.connect("127.0.0.1", app.fake.port)
    await client.attach(app.fake.pid, 0)
    config.debug_session_path().write_text(json.dumps({"pid": app.fake.pid}))
    return client


async def test_app_left_by_a_lost_session_is_let_go(app, monkeypatch):
    app = app()
    client = await left_behind(app)
    await app.assert_free()
    client.close()


async def test_lost_session_is_closed_once_the_console_answers(app, monkeypatch):
    monkeypatch.setattr(debugger, "RECOVER_EVERY", 0.1)
    app = app()
    connect, tries = Client.connect, []

    async def silent(host, port):
        tries.append(host)
        raise DebugError("no answer")

    with monkeypatch.context() as patch:
        patch.setattr(Client, "connect", silent)
        config.debug_session_path().write_text(json.dumps({"pid": 1}))
        await until(lambda: len(tries) > 1)
        assert config.debug_session_path().exists()
    assert Client.connect == connect
    await until(lambda: not config.debug_session_path().exists())


@pytest.mark.parametrize("left", ["", "[]", "{}", '{"pid": "x"}', '{"pid": 1e999}'])
async def test_damaged_record_of_a_session_is_dropped(app, left):
    app()
    config.debug_session_path().write_text(left)
    await until(lambda: not config.debug_session_path().exists())


async def test_connection_lost_is_not_taken_for_a_clean_end(app, monkeypatch):
    monkeypatch.setattr(debugger, "RECOVER_EVERY", 0.1)
    app = app()
    await app.attach()

    async def silent(host, port):
        raise DebugError("no answer")

    with monkeypatch.context() as patch:
        patch.setattr(Client, "connect", silent)
        app.daemon.debugger.session.target.client._events[1].close()
        result = await server.debug_continue()
        assert result["state"] == "ended" and "connection lost" in result["why"]
        await asyncio.sleep(0.3)
        assert config.debug_session_path().exists()
    await until(lambda: not config.debug_session_path().exists())
    await app.assert_free()


async def test_attaching_again_first_closes_the_lost_session(app):
    app = app()
    client = await left_behind(app)
    alone = debugger.Debugger("127.0.0.1", app.fake.port, 0)
    async with app.daemon.debugger.lock:  # the daemon would do it by itself
        assert (await alone.attach(str(app.program), "turn", 5))["state"] == "stopped"
        await alone.detach()
    client.close()


async def test_abandoned_command_is_not_done_by_half(app):
    app = app()
    await app.attach()
    gdb = app.daemon.debugger.session.gdb
    command = gdb.command

    async def slow(text):
        answer = await command(text)
        await asyncio.sleep(0.2)
        return answer

    gdb.command = slow
    with pytest.raises(protocol.DaemonError, match="no answer"):
        await protocol.call({"cmd": "debug_watch", "expression": "g_counter.turns"}, timeout=0.3)
    gdb.command = command
    assert (await server.debug_state())["breakpoints"] == ["watch g_counter.turns"]


async def silent(host, port):
    raise DebugError("no answer")


async def test_failed_attach_keeps_the_record_of_a_frozen_app(app, monkeypatch):
    app = app()
    with monkeypatch.context() as patch:
        patch.setattr(Client, "connect", silent)
        config.debug_session_path().write_text(json.dumps({"pid": app.fake.pid}))
        for elf in (str(app.program), "/none"):
            with pytest.raises(ToolError, match="may still be frozen"):
                await server.debug_attach(elf, "turn")
        assert config.debug_session_path().exists()
    assert (await app.attach())["state"] == "stopped"


async def test_app_is_let_go_when_gdb_hangs(app, monkeypatch):
    app = app()
    await app.attach()
    await server.debug_break("twice")
    session = app.daemon.debugger.session
    session.gdb._process.send_signal(signal.SIGSTOP)
    session.gdb.stopped.clear()  # it was told to run, and never said anything else
    session.last_use = session.target.stopped_at = time.monotonic() - 10
    with pytest.raises(ToolError, match="gdb does not answer"):
        await server.debug_wait(timeout=1)
    with pytest.raises(ToolError, match="gdb does not answer"):
        await server.debug_state()
    monkeypatch.setattr(debugger, "IDLE_STOPPED", 0.4)
    await app.assert_free()


async def test_app_that_never_goes_on_is_let_go(app, monkeypatch):
    app = app()
    await app.attach()
    await server.debug_break("twice")
    await server.debug_continue()

    async def refuse(step=None):
        raise DebugError("this thread is in a system call")

    monkeypatch.setattr(app.daemon.debugger.session.target, "resume", refuse)
    app.daemon.debugger.session.server.refusals = MAX_REFUSALS - 1  # gdb insisted
    with contextlib.suppress(ToolError):
        await app.daemon.debugger.session.gdb.run("-exec-continue")
    await app.assert_free()
    with pytest.raises(ToolError, match=r"could not go on \(this thread is in a system call\)"):
        await server.debug_state()


async def test_refused_steps_do_not_end_the_session(app, monkeypatch):
    app = app()
    await app.attach()

    async def refuse(step=None):
        raise DebugError("this thread is in a system call")

    with monkeypatch.context() as patch:
        patch.setattr(app.daemon.debugger.session.target, "resume", refuse)
        for _ in range(MAX_REFUSALS + 2):
            with pytest.raises(ToolError, match="in a system call"):
                await server.debug_step("over")
    assert (await server.debug_step("over"))["why"] == "step done"
    app.daemon.debugger.session.gdb._process.kill()
    await app.assert_free()
    with pytest.raises(ToolError, match="gdb ended"):  # not the old refusals
        await server.debug_state()


async def test_slow_resume_is_not_taken_for_a_gdb_that_hangs(app, monkeypatch):
    monkeypatch.setattr(debugger, "GDB_SILENT", 1.2)
    app = app()
    await app.attach()
    await server.debug_break("twice")
    target = app.daemon.debugger.session.target
    target.stopped_at -= 10
    apply = target._apply

    async def slow():
        await asyncio.sleep(1.1)
        await apply()

    monkeypatch.setattr(target, "_apply", slow)
    assert await server.debug_continue(timeout=1) == {"state": "running"}
    assert (await server.debug_wait())["why"] == "breakpoint at twice"


async def test_app_that_ends_while_stopped_is_told(app):
    app = app()
    await app.attach()
    target = app.daemon.debugger.session.target

    async def exited():
        return True

    target.exited = exited
    target.client._writer.close()  # as the payload does then
    with pytest.raises(ToolError, match="the app ended"):
        await server.debug_print("g_counter")


async def test_unconfirmed_detach_is_told(app, monkeypatch):
    app = app()
    await app.attach()

    async def lost(self):
        raise ps4debug.SessionLost("no answer")

    with monkeypatch.context() as patch:
        patch.setattr(Client, "connect", silent)
        patch.setattr(Client, "detach", lost)
        assert "did not confirm" in await server.debug_detach()
        assert config.debug_session_path().exists()
    app.daemon.debugger._recover_at = 0
    await until(lambda: not config.debug_session_path().exists())


async def test_unexpected_error_does_not_stop_the_watch_over_the_app(app, monkeypatch):
    app = app()
    await app.attach()
    failures = []

    def fail(self, now):
        failures.append(now)
        raise RuntimeError("surprise")

    with monkeypatch.context() as patch:
        patch.setattr(debugger.Debugger, "_forgotten", fail)
        await until(lambda: len(failures) > 1)
    monkeypatch.setattr(debugger, "IDLE_STOPPED", 0.4)
    await app.assert_free()


async def test_attach_that_cannot_show_the_stop_lets_the_app_go(app, monkeypatch):
    app = app()

    async def fail(*_):
        raise DebugError("surprise")

    with monkeypatch.context() as patch:
        patch.setattr(debugger.Debugger, "_describe", fail)
        with pytest.raises(ToolError, match="surprise"):
            await app.attach()
    await app.assert_free()
    assert (await app.attach())["state"] == "stopped"


async def test_queued_attach_does_not_delay_the_end(app):
    app = app()
    request = {"cmd": "debug_attach", "elf": str(app.program), "stop_at": "crash", "timeout": 30}
    calls = [asyncio.create_task(protocol.call(request, autostart=False)) for _ in range(3)]
    await until(lambda: app.fake.debugging)
    app.daemon.stopping.set()
    await until(lambda: not app.fake.debugging)
    await until(lambda: not app.daemon.debugger.active)
    await asyncio.gather(*calls, return_exceptions=True)


async def test_failing_to_clean_up_still_ends_the_session(app, monkeypatch):
    app = app()
    await app.attach()

    def fail(self):
        raise PermissionError("surprise")

    with monkeypatch.context() as patch:
        patch.setattr(debugger.Debugger, "_forget", fail)
        assert await server.debug_detach() == "detached"
    assert await server.debug_detach() == "nothing was being debugged"


# Values and names of C++


async def test_innermost_variable_is_the_one_shown(app, values):
    await app(program=values).attach()
    await server.debug_break(f"values.cpp:{line('shadow', VALUES)}")
    assert (await server.debug_continue())["locals"]["value"] == "222"


async def test_a_reference_is_watched_where_it_points(app, values):
    await app(program=values).attach()
    await server.debug_break("through")
    before = int((await server.debug_continue())["arguments"]["reference"].split()[-1])
    assert (await server.debug_watch("reference"))["size"] == 4
    found = await server.debug_continue()
    assert found["why"] == f"reference changed from {before} to {before + 1}"
    assert found["stack"][0].startswith("#0 through")


async def test_bit_fields_are_not_watched(app, values):
    await app(program=values).attach()
    for name in (
        "g_flags.low",
        "g_flags.high",
        "(&g_flags)->low",
        "(g_flags.high)",
        "((&g_zeros)->low)",
    ):
        with pytest.raises(ToolError, match="bit-field"):
            await server.debug_watch(name)
    assert (await server.debug_watch("g_flags.other"))["size"] == 2


async def test_bit_fields_of_a_class_are_told_from_the_rest(app, values):
    await app(program=values).attach()
    await server.debug_break(f"values.cpp:{line('method', VALUES)}")
    await server.debug_continue()
    own = ("own", "this->own", "this->hidden", "this->part", "inner.count")
    for name in (*own, "inherited", "g_child.inherited", "Base.inherited"):
        with pytest.raises(ToolError, match="bit-field"):
            await server.debug_watch(name)
    own = ("count", "whole_turns", "hidden", "this->whole", "beside")
    for name in (*own, "g_child.count", "g_child.reference", "Base.plain", "g_covers.inherited"):
        await server.debug_watch(name)
        await server.debug_watch(name, remove=True)


def test_class_as_gdb_shows_it():
    shown = """type = struct A : public B, private virtual ns::C<int, D<3> > {
    unsigned int one : 3;
    struct {
        int two : 2;
    } named;
    union {
        int three : 4;
        struct {int four : 1;} deep[2];
    };
  public:
    int five;
    A(int);
}
"""
    fields = {"one": True, "three": True, "five": False}
    assert debugger.read_class(shown) == (fields, ["B", "ns::C<int, D<3> >"])
    assert debugger.read_class("type = int\n") == ({}, [])


async def test_watching_again_moves_to_the_new_address(app, values):
    await app(program=values).attach()
    await server.debug_break("bump")
    await server.debug_continue()
    first = await server.debug_watch("record->hits")
    assert (await server.debug_watch("record->hits"))["address"] == first["address"]
    assert "record->hits changed" in (await server.debug_continue())["why"]
    assert (await server.debug_continue())["why"] == "breakpoint at bump"
    second = await server.debug_watch("record->hits")
    assert second["address"] != first["address"]
    assert second["breakpoints"] == ["break bump", "watch record->hits"]
    found = await server.debug_continue()
    assert "record->hits changed" in found["why"]
    assert await server.debug_print("&record->hits == (long *) " + second["address"]) == "true"


async def test_a_watch_moves_with_every_register_taken(app, values):
    await app(program=values).attach()
    await server.debug_break("bump")
    await server.debug_continue()
    first = await server.debug_watch("record->hits")
    await server.debug_watch("g_unused[0]")
    await server.debug_watch("g_unused[1]")
    await server.debug_break("bump", remove=True)
    await server.debug_break("bump")
    while (await server.debug_continue())["why"] != "breakpoint at bump":
        pass
    assert (await server.debug_watch("record->hits"))["address"] != first["address"]


async def test_types_without_a_name_are_watched(app, values):
    await app(program=values).attach()
    await server.debug_watch("g_mode")
    assert "g_mode changed from " in (await server.debug_continue())["why"]


async def test_place_in_a_template(app, values):
    app = app(program=values)
    with pytest.raises(ToolError, match="full signature"):
        await app.attach(f"values.cpp:{line('twin', VALUES)}")
    assert (await app.attach("twin<int>"))["stack"][0].startswith("#0 twin<int>")


# What it refuses


def test_program_with_endless_names_does_not_fill_the_memory():
    names, count = b"a" * 4_000_000 + b"\0", 400
    ident = b"\x7fELF\x02\x01"
    sizes = (64, 56, 0, 64, count, 0)
    header = struct.pack("<16sHHIQQQI6H", ident, 3, 62, 1, 0, 0, 64, 0, *sizes)
    offset = 64 + 64 * count
    section = struct.pack("<IIQQQQ24x", 0, 3, 0, 0, offset, len(names))
    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match="damaged"):
            debugger.parse_program(header + section * count + names)
        assert tracemalloc.get_traced_memory()[1] < 30_000_000
    finally:
        tracemalloc.stop()


async def test_memory_of_gdb_is_limited():
    gdb = await Gdb.start()
    try:
        soft, hard = resource.prlimit(gdb._process.pid, resource.RLIMIT_DATA)
        assert 0 < soft == hard < 1 << 30  # -1 is no limit
    finally:
        await gdb.close()


async def test_attach_needs_the_program_that_is_running(app, program, tmp_path):
    app = app()
    other = compile_debuggee(tmp_path / "other", "-O2")
    cut = tmp_path / "cut"
    cut.write_bytes(program.read_bytes()[:5000])
    text = tmp_path / "text"
    text.write_text("not a program")
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    for path, error in (
        (other, "its code is different"),
        (cut, "damaged"),
        (text, "not an x86-64 program"),
        (pipe, "not a file of this user"),
        (tmp_path, "directory|not a file"),
        (tmp_path / "none", "cannot read"),
        ("debuggee", "absolute path"),
        ("/bin/ls", "not a file of this user"),
    ):
        with pytest.raises(ToolError, match=error):
            await server.debug_attach(str(path), "turn")
    with pytest.raises(ToolError, match="not defined"):
        await app.attach("nothing_like_this")
    assert not app.fake.log and not config.debug_session_path().exists()


async def test_a_new_build_does_not_reach_gdb(app, tmp_path):
    app = app()
    app.program = tmp_path / "debuggee"
    shutil.copy(app.fake.command[0], app.program)
    await app.attach()
    app.program.write_bytes(b"rebuilt")
    assert (await server.debug_step("over"))["why"] == "step done"


async def test_a_place_is_only_a_place(app):
    await app().attach()
    for place in (
        "turn if 1",
        "turn thread 1",
        "-force-condition turn",
        "*0x10",
        "debuggee.c:1 if 1",
    ):
        with pytest.raises(ToolError):
            await server.debug_break(place)


async def test_one_session_at_a_time(app):
    app = app()
    await app.attach()
    with pytest.raises(ToolError, match="already debugging"):
        await app.attach()


async def test_firewall_is_explained_and_the_app_is_not_touched(app, monkeypatch):
    monkeypatch.setattr(ps4debug, "CONNECT_BACK_TIMEOUT", 0.3)
    app = app()
    app.fake.connect_back = False
    with pytest.raises(ToolError, match="ufw allow"):
        await app.attach()
    assert not app.fake.log


HOSTILE = [
    '$_shell("touch {}")',
    '1 + $_shell("touch {}")',
    '$_gdb_setting("height") + $_shell("touch {}")',
    "turn\n!touch {}",
    'turn\r-interpreter-exec console "shell touch {}"',
    '" \n1-interpreter-exec console "shell touch {}',
    '\\" --thread 1 "$_shell(\\"touch {}\\")',
    'turn if $_shell("touch {}")',
    "| touch {}",
    '-interpreter-exec console "shell touch {}"',
]


@pytest.mark.parametrize("text", HOSTILE)
async def test_no_text_runs_a_program(app, tmp_path, text, monkeypatch):
    """With a real shell, so that only the checks on the text are in the way."""
    monkeypatch.setattr("ps4_console_mcp.gdb.ENVIRONMENT", {"SHELL": "/bin/sh"})
    app = app()
    mark = tmp_path / "ran"
    hostile = text.format(mark)
    with pytest.raises(ToolError):
        await app.attach(hostile)
    with pytest.raises(ToolError):
        await server.debug_attach(hostile, "turn")
    await app.attach()
    for call in (
        server.debug_break(hostile),
        server.debug_watch(hostile),
        server.debug_print(hostile),
        server.debug_step(hostile),
    ):
        with pytest.raises(ToolError):
            await call
    assert (await server.debug_state())["breakpoints"] == []
    assert not mark.exists()


async def test_gdb_is_locked_down(tmp_path):
    gdb = await Gdb.start()
    mark = tmp_path / "ran"
    try:
        for setting in (
            "auto-load python-scripts",
            "auto-load gdb-scripts",
            "may-write-memory",
            "may-write-registers",
            "may-call-functions",
        ):
            assert await gdb.command(f"-gdb-show {setting}") == {"value": "off"}
        answer = await gdb.command(f'-data-evaluate-expression "$_shell(\\"touch {mark}\\")"')
        assert answer["value"] != "0" and not mark.exists()
    finally:
        await gdb.close()


async def test_scripts_inside_the_program_do_not_run(app, tmp_path):
    """gdb runs what it finds in this section, when allowed to."""
    app = app()
    mark = tmp_path / "ran"
    script = tmp_path / "script"
    script.write_bytes(b"\x04inline\nopen(%r, 'w')\n\0" % str(mark))
    hostile = tmp_path / "hostile"
    subprocess.run(  # noqa: ASYNC221
        ["objcopy", "--add-section", f".debug_gdb_scripts={script}", app.program, hostile],
        check=True,
    )
    app.program = hostile
    await app.attach()
    assert not mark.exists()


async def test_nothing_is_changed_in_the_app(app):
    await app().attach()
    before = await server.debug_print("g_counter.turns")
    for text in ("g_counter.turns = 5", "g_counter.turns++", "$rax = 1", "twice(2)"):
        with pytest.raises(ToolError, match="(?i)not allowed|off|cannot"):
            await server.debug_print(text)
    assert await server.debug_print("g_counter.turns") == before


async def test_long_values_are_cut(app, monkeypatch):
    monkeypatch.setattr(debugger, "MAX_PRINT", 50)
    await app().attach()
    value = await server.debug_print("*(unsigned char (*)[60]) &turn")
    assert len(value) < 80 and value.endswith(" characters)")


@pytest.mark.parametrize("text", ["$rip", "$pc + 1", "a[0]@5", "(int)$eflags", "$r8", "x->y"])
def test_expressions_that_are_fine(text):
    assert check_expression(text) == text


@pytest.mark.parametrize("text", ["", " ", "a" * 301, "$", "$1", "$ripe", "$r", "a\0", None, 5])
def test_expressions_that_are_not(text):
    with pytest.raises(ValueError):
        check_expression(text)


@pytest.mark.parametrize(
    "request_,error",
    [
        ({"cmd": "debug_attach", "elf": "/x", "stop_at": 5}, "location"),
        ({"cmd": "debug_attach", "elf": 5, "stop_at": "turn"}, "absolute path"),
        ({"cmd": "debug_attach", "elf": "/x", "stop_at": "turn", "timeout": 1000}, "timeout"),
        ({"cmd": "debug_break", "location": "turn", "remove": "yes"}, "remove"),
        ({"cmd": "debug_step", "kind": ["into"]}, "kind"),
        ({"cmd": "debug_print", "expression": "1", "thread": "1 --frame 2"}, "thread"),
        ({"cmd": "debug_print", "expression": "1", "frame": -1}, "frame"),
        ({"cmd": "debug_continue", "timeout": 91}, "timeout"),
        ({"cmd": "debug_state"}, "debug_attach"),
    ],
)
async def test_bad_requests(app, request_, error):
    app()
    response = await protocol.call(request_, autostart=False)
    assert response["ok"] is False and error in response["error"]


def test_values_from_gdb():
    text = r'a="x\"y",b=[],c={d="1"},e=[f={g="2"},f={g="3"}],h=["4","5"],i="\303\247\n\\n"'
    assert _Parser(text).results() == {
        "a": 'x"y',
        "b": [],
        "c": {"d": "1"},
        "e": [{"g": "2"}, {"g": "3"}],
        "h": ["4", "5"],
        "i": "ç\n\\n",
    }
    with pytest.raises(DebugError):
        _Parser("a=5").results()


# Loading


class Loader:
    """BinLoader: takes whatever arrives, and the debugger starts."""

    def __init__(self, monkeypatch, app, starts=True):
        self.received: list[bytes] = []
        self.starts, self.app = starts, app
        monkeypatch.setattr(payload, "SHA256", hashlib.sha256(b"payload").hexdigest())
        monkeypatch.setattr(payload, "START_TIMEOUT", 1.2)
        self.monkeypatch = monkeypatch

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._on_client, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        load = payload.load
        self.monkeypatch.setattr(payload, "load", lambda host, to: load(host, to, port))
        return self

    async def __aexit__(self, *_):
        self.server.close()

    async def _on_client(self, reader, writer):
        self.received.append(await reader.read())
        writer.close()
        if self.starts:
            self.app.daemon.debugger.port = self.app.fake.port


@pytest.fixture
def release_file(tmp_path, monkeypatch):
    path = tmp_path / "release.bin"
    path.write_bytes(b"payload")
    monkeypatch.setattr(payload, "URL", path.as_uri())
    return path


async def test_debugger_is_loaded_once(app, monkeypatch, release_file):
    app = app()
    real = payload.is_loaded

    async def is_loaded(host, port):
        return bool(loader.received) and await real(host, port)

    monkeypatch.setattr(payload, "is_loaded", is_loaded)
    async with Loader(monkeypatch, app) as loader:
        assert "no password" in await server.debug_load()
        assert loader.received == [b"payload"]
        assert await server.debug_load() == "it was already loaded"
        assert loader.received == [b"payload"]
    release_file.unlink()
    assert payload.fetch() == b"payload"  # kept


async def test_another_file_is_never_sent(app, monkeypatch, release_file):
    app = app()
    app.daemon.debugger.port = 9
    release_file.write_bytes(b"something else")
    async with Loader(monkeypatch, app) as loader:
        with pytest.raises(ToolError, match="nothing was sent"):
            await server.debug_load()
        config.cache_dir().mkdir(parents=True, exist_ok=True)
        (config.cache_dir() / "ps4debug-ng-1.3.5.bin").write_bytes(b"swapped")
        with pytest.raises(ToolError, match="nothing was sent"):
            await server.debug_load()
        assert not loader.received


async def test_payload_that_does_not_start(app, monkeypatch, release_file):
    app = app()
    app.daemon.debugger.port = 9
    async with Loader(monkeypatch, app, starts=False) as loader:
        with pytest.raises(ToolError, match="did not start"):
            await server.debug_load()
        assert len(loader.received) == 1


async def test_loader_is_off(app, monkeypatch, release_file):
    app().daemon.debugger.port = 9
    monkeypatch.setattr(payload, "SHA256", hashlib.sha256(b"payload").hexdigest())
    load = payload.load
    monkeypatch.setattr(payload, "load", lambda host, port: load(host, port, 9))
    with pytest.raises(ToolError, match="enable BinLoader"):
        await server.debug_load()


async def test_attach_without_the_debugger_says_so(app, program):
    app().daemon.debugger.port = 9
    with pytest.raises(ToolError, match="not loaded on the console"):
        await server.debug_attach(str(program), "turn")


async def test_no_gdb(app, monkeypatch):
    app = app()
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "gdb" else which(name))
    with pytest.raises(ToolError, match="gdb is not installed"):
        await app.attach()
    assert not app.fake.log
