import asyncio

import pytest
from conftest import CLOSED_PORT, running

from ps4_console_mcp import ftp, klog, server
from ps4_console_mcp.console import Console
from ps4_console_mcp.daemon import Daemon

REPORT = """\
<118>[app] about to fail
A user thread receives a fatal signal
# signal: 11 (SIGSEGV)
# rip: 0000000000401c2c  eflags: 00010206
<118>[other] unrelated line
# 0 0000000000401c2c
<118>[Syscore App] App Crash : PID=0x58, reason=0xb
<118>[SceLncService] notifyAppCrash() titleId={TEST00001}, crashReportMode={0}
"""


@pytest.fixture
def ports(monkeypatch):
    """What each port of the console does: open, refused or silent."""
    answers = {}

    async def port_open(_host, port):
        return answers.get(port) == "open"

    async def port_refused(_host, port):
        return answers.get(port) == "refused"

    monkeypatch.setattr(server, "port_open", port_open)
    monkeypatch.setattr(server, "port_refused", port_refused)
    monkeypatch.setattr(server, "WAIT_EVERY", 0.01)
    return answers


async def test_status_without_the_jailbreak(daemon, ports):
    ports[9295] = "open"
    async with running(daemon):
        result = await server.status()
    assert (result["console"], result["jailbreak"]) == ("on", "not detected")
    assert "press" in result["available"]
    assert not {"wake", "klog", "push_pkg", "crash_report"} & set(result["available"])
    assert "load GoldHEN" in result["hints"][0]


async def test_status_with_the_jailbreak(daemon, ports):
    ports.update({9295: "open", ftp.PORT: "open"})
    async with running(daemon):
        result = await server.status()
        assert (result["console"], result["jailbreak"]) == ("on", "active")
        assert "push_pkg" in result["available"] and "klog" not in result["available"]
        assert len(result["hints"]) == 1 and "klog is off" in result["hints"][0]
        daemon.klog_reader.connected = True
        result = await server.status()
        assert {"klog", "crash_report"} <= set(result["available"]) and result["hints"] == []


async def test_status_tells_resting_from_off(daemon, ports):
    async with running(daemon):
        assert (await server.status())["console"] == "unreachable"
        ports[9295] = "refused"
        result = await server.status()
    assert result["console"] == "resting" and result["available"] == ["wait_console", "wake"]


async def test_wait_console(daemon, ports):
    async with running(daemon):
        assert await server.wait_console("jailbreak", timeout=1) == "jailbreak: not in 1 s"
        waiting = asyncio.create_task(server.wait_console("jailbreak", timeout=5))
        await asyncio.sleep(0.05)
        assert not waiting.done()
        ports[ftp.PORT] = "open"
        assert await waiting == "jailbreak: yes"
        ports[9295] = "open"
        assert await server.wait_console("on", timeout=1) == "on: yes"
        ports.clear()
        ports[9295] = "refused"
        assert await server.wait_console("resting", timeout=1) == "resting: yes"
    with pytest.raises(server.ToolError, match=r"1\.\.90"):
        await server.wait_console("on", timeout=0)


async def test_rest_mode_returns_only_when_asleep(daemon, console, monkeypatch, ports):
    # The port outlives the order, and blinks when the session ends.
    answers = [True, False, True, True, False, False, False]

    async def port_open(_host, _port):
        return answers.pop(0)

    monkeypatch.setattr(server, "port_open", port_open)
    async with running(daemon):
        daemon.klog_reader.connected = True
        assert await server.rest_mode() == "the console is in rest mode"
        assert not daemon.klog_reader.connected
    assert console.standby and answers == []


async def test_crash_report(daemon):
    async with running(daemon):
        assert (await server.crash_report())["crashes"] == []
        for line in REPORT.splitlines() * 2:
            daemon.klog.add(line)
        first, second = (await server.crash_report())["crashes"]
        assert (first["line"], second["line"]) == (2, 10)
        assert (first["title_id"], first["reason"]) == ("TEST00001", "0xb")
        assert first["details"] == [
            "signal: 11 (SIGSEGV)",
            "rip: 0000000000401c2c  eflags: 00010206",
            "0 0000000000401c2c",
        ]
        assert [c["line"] for c in (await server.crash_report(since=5))["crashes"]] == [10]


def test_a_crash_report_is_bounded():
    lines = [klog.Line(1, 0, klog.CRASH)]
    lines += [klog.Line(i, 0, f"# {i}") for i in range(2, 3000)]
    (crash,) = klog.find_crashes(lines)
    assert len(crash["details"]) == klog.MAX_DETAILS


def test_list_apps_gives_only_title_ids(ftp_console):
    root, port = ftp_console
    for name in ("TEST00002", "TEST00001", "notes", "TEST1"):
        (root / "user/app" / name).mkdir(parents=True)
    assert ftp.list_apps("127.0.0.1", port) == ["TEST00001", "TEST00002"]
    with pytest.raises(ftp.FtpError):
        ftp.list_apps("127.0.0.1", CLOSED_PORT)


async def test_the_first_status_already_knows_about_klog(paired):
    async def slow_console(_reader, writer):
        await asyncio.sleep(1)
        writer.close()

    listener = await asyncio.start_server(slow_console, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    fresh = Daemon(Console("127.0.0.1"), klog_port=port)
    asking = asyncio.create_task(fresh.handle({"cmd": "status"}))
    await asyncio.sleep(0.05)
    assert not asking.done()
    reading = asyncio.create_task(fresh.klog_reader.run(fresh.stopping))
    assert (await asking)["klog_connected"] is True
    fresh.stopping.set()
    await reading
    listener.close()
